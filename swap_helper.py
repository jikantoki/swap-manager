#!/usr/bin/env python3
"""Privileged helper for スワップマネージャー (xyz.enoki.swapmanager).

Run by the GUI through pkexec (polkit action xyz.enoki.swapmanager.apply).
It recreates /swapfile at one of the whitelisted sizes, or turns it
off entirely (size 0: swapoff, remove the fstab line, delete the
file; partition/zram swap is never disabled):

    build /swapfile.new -> chmod 600 -> mkswap
    -> swapoff /swapfile (if active)
    -> rename old to /swapfile.old, new to /swapfile
    -> swapon /swapfile
    -> ensure the /swapfile line in /etc/fstab
    -> remove /swapfile.old

Building the new file first and keeping the old one until swapon has
succeeded means a failure at any point can restore the previous state.
The size is restricted to a whitelist and the paths are fixed in real
(non-dry-run) mode, so this helper cannot be used as a general
root file/command tool.

Output is a single JSON object on stdout:
    {"ok": true, "steps": [...], "warnings": [...], ...}
    {"ok": false, "error": "...", "steps": [...]}
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from swap_common import (  # noqa: E402
    ALLOWED_SIZES_MIB,
    FSTAB_PATH,
    MIB,
    SWAPFILE_PATH,
    classify_state,
    format_bytes,
    read_meminfo,
    read_swaps,
    size_label,
)

UNSUPPORTED_FSTYPES = {"tmpfs", "ramfs", "overlay", "squashfs"}


class HelperError(Exception):
    """User-facing failure; message is shown in the GUI as-is."""


def default_runner(argv: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=600)
    return proc.returncode, proc.stdout, proc.stderr


def ensure_fstab_content(text: str, swapfile_path: str = SWAPFILE_PATH) -> str:
    """Return fstab content with exactly one canonical swapfile line.

    Other entries (including partition/zram swap) are preserved.
    Commented-out lines are kept as comments.
    """
    kept: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            fields = stripped.split()
            if fields and fields[0] == swapfile_path:
                continue  # replaced by the canonical line below
        kept.append(line.rstrip())
    while kept and kept[-1] == "":
        kept.pop()
    kept.append(f"{swapfile_path} none swap sw 0 0")
    return "\n".join(kept) + "\n"


def remove_fstab_content(text: str, swapfile_path: str = SWAPFILE_PATH) -> str:
    """Return fstab content with every active swapfile line removed.

    Other entries (including partition/zram swap) and commented-out
    lines are preserved.
    """
    kept: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            fields = stripped.split()
            if fields and fields[0] == swapfile_path:
                continue
        kept.append(line.rstrip())
    while kept and kept[-1] == "":
        kept.pop()
    return "\n".join(kept) + "\n" if kept else ""


def fstab_has_swapfile_line(text: str, swapfile_path: str = SWAPFILE_PATH) -> bool:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            fields = stripped.split()
            if fields and fields[0] == swapfile_path:
                return True
    return False


def _read_fstab(fstab_path: str) -> tuple[str, int]:
    try:
        with open(fstab_path, "r", encoding="utf-8", errors="replace") as fh:
            original = fh.read()
        mode = stat.S_IMODE(os.stat(fstab_path).st_mode)
    except FileNotFoundError:
        original, mode = "", 0o644
    return original, mode


def _write_fstab_atomic(fstab_path: str, content: str, mode: int) -> None:
    tmp_path = fstab_path + ".swap-manager.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.chmod(tmp_path, mode)
    os.replace(tmp_path, fstab_path)


def _transform_fstab(fstab_path: str, swapfile_path: str, transform) -> tuple[str | None, str, bool]:
    """Apply `transform(original, swapfile_path)` to fstab.

    Returns (backup_path, original_content, changed).  The backup
    (.swap-manager.bak) holds the pre-change content when there was any.
    """
    original, mode = _read_fstab(fstab_path)
    new_content = transform(original, swapfile_path)
    if new_content == original:
        return None, original, False
    backup_path = None
    if original:
        backup_path = fstab_path + ".swap-manager.bak"
        with open(backup_path, "w", encoding="utf-8") as fh:
            fh.write(original)
        os.chmod(backup_path, 0o644)
    _write_fstab_atomic(fstab_path, new_content, mode)
    return backup_path, original, True


def write_fstab(fstab_path: str, swapfile_path: str) -> str | None:
    """Ensure the swapfile line in fstab; return backup path or None."""
    backup_path, _original, _changed = _transform_fstab(
        fstab_path, swapfile_path, ensure_fstab_content
    )
    return backup_path


def remove_fstab_line(fstab_path: str, swapfile_path: str) -> str | None:
    """Remove the swapfile line(s) from fstab; return backup path or None."""
    backup_path, _original, _changed = _transform_fstab(
        fstab_path, swapfile_path, remove_fstab_content
    )
    return backup_path


def filesystem_type_for(path: str, mounts_path: str = "/proc/mounts") -> str:
    """Best-effort fstype of the filesystem containing `path`."""
    target = os.path.abspath(os.path.dirname(path) or "/")
    best_mount, best_type = "", ""
    try:
        with open(mounts_path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return ""
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        mountpoint = parts[1].replace("\\040", " ")
        fstype = parts[2]
        if target == mountpoint or target.startswith(mountpoint.rstrip("/") + "/"):
            if len(mountpoint) >= len(best_mount):
                best_mount, best_type = mountpoint, fstype
    return best_type


def _run(runner, argv: list[str], what: str) -> None:
    code, _out, err = runner(argv)
    if code != 0:
        detail = (err or "").strip().splitlines()
        suffix = f"（{detail[-1]}）" if detail else ""
        raise HelperError(f"{what}に失敗しました{suffix}")


def _apply_off(
    *,
    swapfile_path: str,
    fstab_path: str,
    proc_swaps_path: str,
    runner,
    dry_run: bool,
    entries,
    managed,
    was_active: bool,
    file_exists: bool,
    existing_size: int,
) -> dict:
    """Turn the managed swapfile off: swapoff, drop fstab line, delete file.

    Partition/zram swap is never touched.  On failure, restore as much
    as possible (fstab content, the file itself, and re-swapon).
    """
    steps: list[str] = []
    warnings: list[str] = []
    old_path = swapfile_path + ".old"

    try:
        original_fstab, fstab_mode = _read_fstab(fstab_path)
    except OSError as exc:
        raise HelperError(
            f"{fstab_path} を読めないため、安全のため変更しません（{exc}）。"
        ) from exc
    has_fstab_line = fstab_has_swapfile_line(original_fstab, swapfile_path)

    if not (was_active or file_exists or has_fstab_line):
        kinds = {e.kind for e in entries}
        if kinds & {"partition", "zram"}:
            raise HelperError(
                f"オフにする対象の {swapfile_path} がありません。"
                "パーティション／zram のスワップはこのアプリでは無効化しません。"
            )
        raise HelperError(
            f"すでにオフです（{swapfile_path} も {fstab_path} の登録もありません）。"
        )

    plan = []
    if was_active:
        plan.append(f"swapoff {swapfile_path}")
    if has_fstab_line:
        plan.append(f"{fstab_path} から {swapfile_path} の行を除去（変更前を .bak に保存）")
    if file_exists:
        plan.append(f"{swapfile_path} ファイルを削除")
    if not plan:  # pragma: no cover - guarded by has-target check above
        plan.append("変更なし")

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "action": "off",
            "size_bytes": 0,
            "size_label": size_label(0),
            "swapfile": swapfile_path,
            "was_active": was_active,
            "existing_size_bytes": existing_size,
            "steps": plan,
            "warnings": warnings,
        }

    swapped_off = False
    moved_to_old = False
    fstab_changed = False
    fstab_backup = None
    try:
        if was_active:
            _run(runner, ["swapoff", swapfile_path], "swapoff")
            swapped_off = True
            steps.append(f"swapoff {swapfile_path} しました")
        if file_exists:
            # Move aside first so a later failure can put it back.
            os.replace(swapfile_path, old_path)
            moved_to_old = True
        fstab_backup, _orig, fstab_changed = _transform_fstab(
            fstab_path, swapfile_path, remove_fstab_content
        )
        if fstab_changed:
            steps.append(f"{fstab_path} から {swapfile_path} の行を除去しました")
            if fstab_backup:
                steps.append(f"変更前の {fstab_path} を {fstab_backup} に保存しました")
        if moved_to_old:
            os.unlink(old_path)
            moved_to_old = False
            steps.append(f"{swapfile_path} ファイルを削除しました")
    except (HelperError, OSError) as exc:
        # Restore: fstab content, the file, and its active state.
        try:
            if fstab_changed:
                _write_fstab_atomic(fstab_path, original_fstab, fstab_mode)
                steps.append(f"{fstab_path} を元の内容へ復元しました")
            if moved_to_old and os.path.lexists(old_path) and not os.path.lexists(swapfile_path):
                os.replace(old_path, swapfile_path)
                moved_to_old = False
            if swapped_off and os.path.lexists(swapfile_path):
                code, _o, _e = runner(["swapon", swapfile_path])
                if code == 0:
                    steps.append("元のスワップを復旧しました")
                else:
                    warnings.append(
                        f"元のスワップの再有効化に失敗しました。手動で swapon {swapfile_path} してください。"
                    )
        except OSError:
            warnings.append("元の状態への復旧に失敗しました。手動で確認してください。")
        message = (
            exc.args[0] if isinstance(exc, HelperError)
            else f"スワップをオフにする処理に失敗しました（{exc}）。"
        )
        if warnings:
            message += " " + " ".join(warnings)
        raise HelperError(message) from exc

    still_active = any(
        e.path == swapfile_path and e.kind == "swapfile"
        for e in read_swaps(proc_swaps_path)
    )
    if still_active:
        warnings.append(
            "swapoff 後の一覧にスワップファイルが残っています。swapon --show で確認してください。"
        )

    return {
        "ok": True,
        "dry_run": False,
        "action": "off",
        "size_bytes": 0,
        "size_label": size_label(0),
        "swapfile": swapfile_path,
        "was_active": was_active,
        "existing_size_bytes": existing_size,
        "active_size_bytes": None,
        "fstab_backup": fstab_backup,
        "steps": steps,
        "warnings": warnings,
    }


def apply_swap(
    size_bytes: int,
    *,
    swapfile_path: str = SWAPFILE_PATH,
    fstab_path: str = FSTAB_PATH,
    proc_swaps_path: str = "/proc/swaps",
    meminfo_path: str = "/proc/meminfo",
    mounts_path: str = "/proc/mounts",
    runner=default_runner,
    dry_run: bool = False,
    free_bytes: int | None = None,
    require_root: bool = True,
) -> dict:
    steps: list[str] = []
    warnings: list[str] = []

    if size_bytes // MIB not in ALLOWED_SIZES_MIB or size_bytes % MIB:
        raise HelperError(
            "指定された容量は許可されていません"
            f"（{', '.join(str(s) + 'MiB' for s in ALLOWED_SIZES_MIB)} のみ）。"
        )
    if require_root and not dry_run and os.geteuid() != 0:
        raise HelperError("このヘルパーは管理者権限（pkexec経由）で実行してください。")

    entries = read_swaps(proc_swaps_path)
    state = classify_state(entries, swapfile_path)
    managed = state["managed_swapfile"]
    was_active = managed is not None

    if state["blocked_by_partition"]:
        if size_bytes == 0:
            raise HelperError(
                f"オフにする対象の {swapfile_path} がありません。"
                "パーティションスワップはこのアプリでは無効化しません。"
            )
        raise HelperError(
            "パーティションスワップが使われており、"
            f"{swapfile_path} がありません。"
            "パーティションのリサイズはこのアプリでは行わないため、"
            "変更せずに終了します。"
        )

    if os.path.islink(swapfile_path):
        raise HelperError(f"{swapfile_path} がシンボリックリンクのため、安全のため変更しません。")
    if os.path.isdir(swapfile_path):
        raise HelperError(f"{swapfile_path} がディレクトリのため、変更できません。")
    file_exists = os.path.lexists(swapfile_path)
    existing_size = os.path.getsize(swapfile_path) if file_exists else 0

    new_path = swapfile_path + ".new"
    old_path = swapfile_path + ".old"
    for leftover in (new_path, old_path):
        if os.path.lexists(leftover):
            raise HelperError(
                f"{leftover} が残っています。前回の処理が途中で終わった可能性があるため、"
                "内容を確認して手動で削除してから再実行してください。"
            )

    # Memory safety: swapoff moves used pages back into RAM.
    if managed is not None and managed.used_bytes > 0:
        mem_available = read_meminfo(meminfo_path).get("MemAvailable", 0)
        if mem_available and managed.used_bytes > mem_available:
            raise HelperError(
                f"スワップ使用量（{format_bytes(managed.used_bytes)}）が"
                f"空きメモリ（{format_bytes(mem_available)}）より多いため、"
                "swapoff するとメモリ不足になる恐れがあります。"
                "アプリを閉じてメモリを空けてから再実行してください。"
            )

    if size_bytes == 0:
        return _apply_off(
            swapfile_path=swapfile_path,
            fstab_path=fstab_path,
            proc_swaps_path=proc_swaps_path,
            runner=runner,
            dry_run=dry_run,
            entries=entries,
            managed=managed,
            was_active=was_active,
            file_exists=file_exists,
            existing_size=existing_size,
        )

    fstype = filesystem_type_for(swapfile_path, mounts_path)
    if fstype in UNSUPPORTED_FSTYPES:
        raise HelperError(
            f"{swapfile_path} のあるファイルシステム（{fstype}）では"
            "スワップファイルを作成できません。"
        )

    parent = os.path.dirname(os.path.abspath(swapfile_path))
    if free_bytes is None:
        free_bytes = shutil.disk_usage(parent).free
    # The new file is built next to the old one, so the full new size
    # must fit in the currently free space.
    if free_bytes < size_bytes:
        raise HelperError(
            f"空き容量が不足しています（必要: {format_bytes(size_bytes)}、"
            f"空き: {format_bytes(free_bytes)}）。"
        )

    plan = [
        f"{new_path} を {size_label(size_bytes)} で作成（fallocate、失敗時は dd）",
        f"chmod 600 {new_path} / mkswap {new_path}",
    ]
    if was_active:
        plan.append(f"swapoff {swapfile_path}")
    if existing_size:
        plan.append(f"{swapfile_path} を {old_path} へ退避し、{new_path} を {swapfile_path} へ置換")
    else:
        plan.append(f"{new_path} を {swapfile_path} へ置換")
    plan += [
        f"swapon {swapfile_path}",
        f"{fstab_path} に「{swapfile_path} none swap sw 0 0」を保証",
    ]
    if existing_size:
        plan.append(f"成功後に {old_path} を削除")

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "action": "resize",
            "size_bytes": size_bytes,
            "size_label": size_label(size_bytes),
            "swapfile": swapfile_path,
            "was_active": was_active,
            "existing_size_bytes": existing_size,
            "fstype": fstype,
            "steps": plan,
            "warnings": warnings,
        }

    def cleanup_new() -> None:
        try:
            if os.path.lexists(new_path):
                os.unlink(new_path)
        except OSError:
            warnings.append(f"{new_path} を削除できませんでした。手動で確認してください。")

    # --- build the new swapfile (old one untouched so far) ---------------
    try:
        fd = os.open(new_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        if fstype == "btrfs":
            # btrfs swapfiles must be NOCOW and uncompressed.
            _run(runner, ["chattr", "+C", new_path], "btrfs の NOCOW 設定")
        code, _out, _err = runner(["fallocate", "-l", str(size_bytes), new_path])
        if code != 0:
            steps.append("fallocate が使えないため dd で作成します")
            _run(
                runner,
                [
                    "dd", "if=/dev/zero", f"of={new_path}",
                    "bs=1M", f"count={size_bytes // MIB}", "status=none",
                ],
                "スワップファイルの作成（dd）",
            )
        os.chmod(new_path, 0o600)
        _run(runner, ["mkswap", new_path], "mkswap")
        steps.append(f"{new_path} を {size_label(size_bytes)} で作成し mkswap しました")
    except HelperError:
        cleanup_new()
        raise
    except OSError as exc:
        cleanup_new()
        raise HelperError(f"スワップファイルの作成に失敗しました（{exc}）。元の状態は変更していません。") from exc

    # --- swapoff old, swap in new -----------------------------------------
    swapped_off = False
    try:
        if was_active:
            _run(runner, ["swapoff", swapfile_path], "swapoff")
            swapped_off = True
            steps.append(f"swapoff {swapfile_path} しました")
        if existing_size:
            os.replace(swapfile_path, old_path)
        os.replace(new_path, swapfile_path)
        os.chmod(swapfile_path, 0o600)
    except (HelperError, OSError) as exc:
        # Restore: put the old file back and re-enable it if needed.
        cleanup_new()
        try:
            if os.path.lexists(old_path) and not os.path.lexists(swapfile_path):
                os.replace(old_path, swapfile_path)
            if swapped_off and os.path.lexists(swapfile_path):
                code, _o, _e = runner(["swapon", swapfile_path])
                if code == 0:
                    steps.append("元のスワップを復旧しました")
                else:
                    warnings.append(
                        f"元のスワップの再有効化に失敗しました。手動で swapon {swapfile_path} してください。"
                    )
        except OSError:
            warnings.append("元の状態への復旧に失敗しました。手動で確認してください。")
        message = exc.args[0] if isinstance(exc, HelperError) else f"置換に失敗しました（{exc}）。"
        raise HelperError(message) from exc

    # --- swapon new ---------------------------------------------------------
    code, _out, err = runner(["swapon", swapfile_path])
    if code != 0:
        detail = (err or "").strip().splitlines()
        suffix = f"（{detail[-1]}）" if detail else ""
        # Roll back to the old file.
        try:
            os.unlink(swapfile_path)
            if os.path.lexists(old_path):
                os.replace(old_path, swapfile_path)
                if was_active:
                    rcode, _o, _e = runner(["swapon", swapfile_path])
                    if rcode == 0:
                        steps.append("新しいスワップの有効化に失敗したため、元のスワップへ復旧しました")
                    else:
                        warnings.append(
                            f"元のスワップの再有効化にも失敗しました。手動で swapon {swapfile_path} してください。"
                        )
        except OSError:
            warnings.append("元の状態への復旧に失敗しました。手動で確認してください。")
        raise HelperError(f"swapon に失敗しました{suffix}。") from None
    steps.append(f"swapon {swapfile_path} しました")

    # --- fstab + cleanup ----------------------------------------------------
    fstab_backup = None
    try:
        fstab_backup = write_fstab(fstab_path, swapfile_path)
        steps.append(f"{fstab_path} の {swapfile_path} 行を保証しました")
        if fstab_backup:
            steps.append(f"変更前の {fstab_path} を {fstab_backup} に保存しました")
    except OSError as exc:
        warnings.append(
            f"スワップ容量は変更できましたが、{fstab_path} の更新に失敗しました（{exc}）。"
            f"再起動後も有効にするには「{swapfile_path} none swap sw 0 0」を手動で追記してください。"
        )

    if os.path.lexists(old_path):
        try:
            os.unlink(old_path)
            steps.append(f"{old_path} を削除しました")
        except OSError:
            warnings.append(f"{old_path} を削除できませんでした。不要であれば手動で削除してください。")

    active_size = None
    for entry in read_swaps(proc_swaps_path):
        if entry.path == swapfile_path and entry.kind == "swapfile":
            active_size = entry.size_bytes
    if active_size is None:
        warnings.append("swapon 後の一覧でスワップファイルを確認できませんでした。swapon --show で確認してください。")

    return {
        "ok": True,
        "dry_run": False,
        "action": "resize",
        "size_bytes": size_bytes,
        "size_label": size_label(size_bytes),
        "swapfile": swapfile_path,
        "was_active": was_active,
        "existing_size_bytes": existing_size,
        "active_size_bytes": active_size,
        "fstab_backup": fstab_backup,
        "steps": steps,
        "warnings": warnings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="スワップマネージャー特権ヘルパー")
    parser.add_argument("--size-mib", type=int, required=True, choices=ALLOWED_SIZES_MIB)
    parser.add_argument("--dry-run", action="store_true", help="計画だけ表示し、何も変更しない")
    # Path overrides exist for tests and are honoured only with --dry-run,
    # so the installed helper always operates on the real fixed paths.
    parser.add_argument("--swapfile", default=SWAPFILE_PATH)
    parser.add_argument("--fstab", default=FSTAB_PATH)
    parser.add_argument("--proc-swaps", default="/proc/swaps")
    parser.add_argument("--meminfo", default="/proc/meminfo")
    parser.add_argument("--mounts", default="/proc/mounts")
    parser.add_argument("--free-mib", type=int, default=None,
                        help="空き容量の上書き（テスト用、--dry-run のみ）")
    args = parser.parse_args(argv)

    overrides_used = (
        args.swapfile != SWAPFILE_PATH
        or args.fstab != FSTAB_PATH
        or args.proc_swaps != "/proc/swaps"
        or args.meminfo != "/proc/meminfo"
        or args.mounts != "/proc/mounts"
        or args.free_mib is not None
    )
    if overrides_used and not args.dry_run:
        print(json.dumps(
            {"ok": False, "error": "パス上書きは --dry-run のときだけ使えます。", "steps": []},
            ensure_ascii=False,
        ))
        return 2

    try:
        result = apply_swap(
            args.size_mib * MIB,
            swapfile_path=args.swapfile,
            fstab_path=args.fstab,
            proc_swaps_path=args.proc_swaps,
            meminfo_path=args.meminfo,
            mounts_path=args.mounts,
            dry_run=args.dry_run,
            free_bytes=(args.free_mib * MIB if args.free_mib is not None else None),
        )
    except HelperError as exc:
        print(json.dumps(
            {"ok": False, "error": str(exc), "steps": []}, ensure_ascii=False
        ))
        return 1
    except Exception as exc:  # last-resort: always answer in JSON
        print(json.dumps(
            {"ok": False, "error": f"予期しないエラー: {exc}", "steps": []},
            ensure_ascii=False,
        ))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
