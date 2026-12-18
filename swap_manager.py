#!/usr/bin/env python3
"""スワップマネージャー (xyz.enoki.swapmanager) GUI.

Ubuntu 向け。現在のスワップ（容量・使用量・種類）を表示し、
オフ / 500MB / 1GB / 2GB / 4GB から選んで /swapfile を作り直す
（オフでは swapoff し、fstab の行とファイル自体を削除する）。
実際の変更は pkexec 経由の特権ヘルパー (swap_helper.py) が行う。

依存は Python 標準ライブラリ + Tkinter のみ。
開発用: SWAP_MANAGER_DRY_RUN=1 で起動すると、適用時に pkexec を使わず
ヘルパーの --dry-run（計画表示のみ）を実行する。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from swap_common import (  # noqa: E402
    APP_ID,
    APP_NAME,
    HELPER_INSTALLED_PATH,
    SIZE_OPTIONS,
    SWAPFILE_PATH,
    classify_state,
    format_bytes,
    read_swaps,
    size_label,
)

REFRESH_MS = 3000


def helper_command(size_mib: int, dry_run: bool) -> list[str]:
    """Command line that runs the privileged helper for `size_mib`."""
    override = os.environ.get("SWAP_MANAGER_HELPER")
    here = os.path.dirname(os.path.abspath(__file__))
    local_helper = os.path.join(here, "swap_helper.py")
    if override:
        base = [override]
    elif os.path.isfile(HELPER_INSTALLED_PATH):
        base = [HELPER_INSTALLED_PATH]
    elif os.path.isfile(local_helper):
        base = [sys.executable, local_helper]
    else:  # pragma: no cover - broken install
        base = [HELPER_INSTALLED_PATH]
    args = ["--size-mib", str(size_mib)]
    if dry_run:
        # No privilege needed: the helper only prints its plan.
        return base + args + ["--dry-run"]
    if base[0] == sys.executable:
        # Development checkout: no polkit policy for this path, so let
        # pkexec run python3 with the helper script.
        return ["pkexec", sys.executable, local_helper] + args
    return ["pkexec", base[0]] + args


def status_dict() -> dict:
    entries = read_swaps()
    state = classify_state(entries)
    return {
        "app_id": APP_ID,
        "swapfile": SWAPFILE_PATH,
        "entries": [e.to_dict() for e in entries],
        "total_size_bytes": state["total_size_bytes"],
        "total_used_bytes": state["total_used_bytes"],
        "partition_only": state["partition_only"],
        "blocked_by_partition": state["blocked_by_partition"],
        "can_apply": state["can_apply"],
        "can_turn_off": state["can_turn_off"],
        "swapfile_exists": os.path.lexists(SWAPFILE_PATH),
    }


class SwapManagerApp:
    def __init__(self, root, dry_run: bool = False):
        import tkinter as tk
        from tkinter import ttk

        self.tk = tk
        self.ttk = ttk
        self.root = root
        self.dry_run = dry_run
        self.busy = False
        self.state = None

        root.title(f"{APP_NAME}" + ("（ドライラン）" if dry_run else ""))
        root.minsize(520, 420)

        frame = ttk.Frame(root, padding=14)
        frame.pack(fill="both", expand=True)

        ttk.Label(frame, text=APP_NAME, font=("", 16, "bold")).pack(anchor="w")
        ttk.Label(
            frame,
            text=f"{SWAPFILE_PATH} の容量を画面から変更できます（{APP_ID}）",
        ).pack(anchor="w", pady=(0, 10))

        # --- current swap -------------------------------------------------
        current = ttk.LabelFrame(frame, text="現在のスワップ", padding=10)
        current.pack(fill="x")
        self.summary_var = tk.StringVar(value="読み込み中…")
        ttk.Label(current, textvariable=self.summary_var, font=("", 11, "bold")).pack(anchor="w")
        self.entries_frame = ttk.Frame(current)
        self.entries_frame.pack(fill="x", pady=(6, 0))
        self.warning_var = tk.StringVar(value="")
        self.warning_label = ttk.Label(
            current, textvariable=self.warning_var, foreground="#b00020", wraplength=470
        )
        self.warning_label.pack(anchor="w", pady=(6, 0))

        # --- size selection ----------------------------------------------
        select = ttk.LabelFrame(frame, text="新しいスワップ容量", padding=10)
        select.pack(fill="x", pady=(12, 0))
        self.size_var = tk.IntVar(value=SIZE_OPTIONS[2][1])  # 1GB default
        radio_row = ttk.Frame(select)
        radio_row.pack(anchor="w")
        self.radios = []
        for label, size in SIZE_OPTIONS:
            radio = ttk.Radiobutton(
                radio_row, text=label, value=size, variable=self.size_var,
                command=self._on_selection_changed,
            )
            radio.pack(side="left", padx=(0, 14))
            self.radios.append(radio)
        ttk.Label(
            select,
            text="推奨は 4GB です。容量は MiB/GiB 換算です（例: 1GB = 1024 MiB）。"
            "適用すると管理者認証のあと /swapfile を作り直し、"
            "/etc/fstab にも登録します。"
            "「オフ」では /swapfile を無効化し、fstab の行と"
            "ファイル自体を削除します（パーティション／zram は触りません）。",
            wraplength=470,
        ).pack(anchor="w", pady=(8, 0))

        # --- actions -------------------------------------------------------
        actions = ttk.Frame(frame)
        actions.pack(fill="x", pady=(14, 0))
        self.refresh_button = ttk.Button(actions, text="再読み込み", command=self.refresh)
        self.refresh_button.pack(side="left")
        self.apply_button = ttk.Button(
            actions, text="適用する", command=self.on_apply
        )
        self.apply_button.pack(side="right")

        self.progress = ttk.Progressbar(frame, mode="indeterminate")
        self.progress.pack(fill="x", pady=(12, 0))
        self.status_var = tk.StringVar(value="")
        ttk.Label(frame, textvariable=self.status_var, wraplength=470).pack(
            anchor="w", pady=(6, 0)
        )

        self.refresh()
        self.root.after(REFRESH_MS, self._auto_refresh)

    # ------------------------------------------------------------------
    def _auto_refresh(self):
        if not self.busy:
            self.refresh(keep_selection=True)
        self.root.after(REFRESH_MS, self._auto_refresh)

    def refresh(self, keep_selection: bool = False):
        ttk = self.ttk
        entries = read_swaps()
        self.state = classify_state(entries)

        for child in self.entries_frame.winfo_children():
            child.destroy()
        if not entries:
            ttk.Label(self.entries_frame, text="スワップは有効になっていません。").pack(anchor="w")
            self.summary_var.set("合計 0 B（未使用）")
        else:
            total_size = self.state["total_size_bytes"]
            total_used = self.state["total_used_bytes"]
            ratio = (total_used / total_size * 100) if total_size else 0
            self.summary_var.set(
                f"合計 {format_bytes(total_size)} / 使用中 {format_bytes(total_used)}"
                f"（{ratio:.0f}%）"
            )
            for entry in entries:
                row = ttk.Frame(self.entries_frame)
                row.pack(fill="x", pady=2)
                ttk.Label(
                    row,
                    text=(
                        f"{entry.path}（{entry.kind_label}）: "
                        f"{format_bytes(entry.size_bytes)} / "
                        f"使用中 {format_bytes(entry.used_bytes)}"
                        f"（{entry.used_ratio * 100:.0f}%）"
                    ),
                ).pack(anchor="w")
                bar = ttk.Progressbar(row, maximum=1000, value=int(entry.used_ratio * 1000))
                bar.pack(fill="x")

        managed = self.state["managed_swapfile"]
        if not keep_selection:
            if managed is not None:
                # Preselect the positive option closest to the current size.
                positive = [opt for opt in SIZE_OPTIONS if opt[1] > 0]
                closest = min(positive, key=lambda opt: abs(opt[1] - managed.size_bytes))
                self.size_var.set(closest[1])
            elif not entries:
                # No swap at all: "オフ" is the current state.
                self.size_var.set(0)

        self._update_warning()
        self._update_buttons()

    def _has_off_target(self) -> bool:
        if not self.state:
            return False
        return bool(
            self.state["managed_swapfile"] is not None
            or os.path.lexists(SWAPFILE_PATH)
        )

    def _on_selection_changed(self):
        self._update_warning()
        self._update_buttons()

    def _update_warning(self):
        if not self.state:
            return
        entries = self.state["entries"]
        off_selected = self.size_var.get() == 0
        if self.state["blocked_by_partition"]:
            if off_selected:
                self.warning_var.set(
                    "⚠ オフにする対象の "
                    f"{SWAPFILE_PATH} がありません。"
                    "パーティションスワップはこのアプリでは無効化しません。"
                )
            else:
                self.warning_var.set(
                    "⚠ パーティションスワップが使われており、"
                    f"{SWAPFILE_PATH} がありません。"
                    "パーティションのリサイズはこのアプリでは行わないため、"
                    "容量変更はできません。"
                )
        elif off_selected and not self._has_off_target():
            kinds = {e.kind for e in entries}
            if kinds & {"partition", "zram"}:
                self.warning_var.set(
                    "⚠ オフにする対象の "
                    f"{SWAPFILE_PATH} がありません。"
                    "パーティション／zram のスワップは無効化しません。"
                )
            else:
                self.warning_var.set(
                    f"ℹ すでにオフです（{SWAPFILE_PATH} はありません）。"
                    "容量を選ぶと新規作成できます。"
                )
        elif off_selected:
            self.warning_var.set(
                f"ℹ 適用すると {SWAPFILE_PATH} を無効化し、"
                "/etc/fstab の行とファイル自体を削除します。"
            )
        elif self.state["other_swapfiles"]:
            names = ", ".join(e.path for e in self.state["other_swapfiles"])
            self.warning_var.set(
                f"ℹ {SWAPFILE_PATH} 以外のスワップファイル（{names}）は変更しません。"
            )
        elif not entries:
            self.warning_var.set(
                f"ℹ 適用すると {SWAPFILE_PATH} を新規作成して有効化します。"
            )
        else:
            self.warning_var.set("")

    def _update_buttons(self):
        can_apply = bool(self.state and self.state["can_apply"]) and not self.busy
        if can_apply and self.size_var.get() == 0 and not self._has_off_target():
            can_apply = False
        self.apply_button.configure(state="normal" if can_apply else "disabled")
        self.refresh_button.configure(state="disabled" if self.busy else "normal")
        for radio in self.radios:
            radio.configure(state="disabled" if self.busy else "normal")

    # ------------------------------------------------------------------
    def on_apply(self):
        from tkinter import messagebox

        size = self.size_var.get()
        label = size_label(size)
        managed = self.state["managed_swapfile"] if self.state else None
        current_text = (
            f"現在の {SWAPFILE_PATH}: {format_bytes(managed.size_bytes)}"
            if managed is not None
            else f"現在の {SWAPFILE_PATH}: なし（新規作成）"
        )
        dry_note = "\n\n※ ドライランモードのため、実際には何も変更しません。" if self.dry_run else ""
        if size == 0:
            confirmed = messagebox.askyesno(
                "スワップをオフにする",
                f"{SWAPFILE_PATH} をオフにします。\n\n"
                f"{current_text}\n"
                "変更後: オフ（スワップファイルなし）\n\n"
                "・管理者認証（pkexec）が表示されます\n"
                "・swapoff して、/etc/fstab の /swapfile の行を除去します"
                "（変更前は .bak に保存）\n"
                "・/swapfile ファイル自体も削除します\n"
                "・パーティション／zram のスワップは無効化しません\n"
                "・スワップ使用量が多いとメモリ不足の恐れがあるため、"
                "その場合は中止します\n\n"
                f"実行しますか？{dry_note}",
                parent=self.root,
            )
        else:
            confirmed = messagebox.askyesno(
                "スワップ容量の変更",
                f"{SWAPFILE_PATH} を {label} で作り直します。\n\n"
                f"{current_text}\n"
                f"変更後: {label}\n\n"
                "・管理者認証（pkexec）が表示されます\n"
                "・作り直しの間、一時的にスワップが無効になります\n"
                "・スワップ使用量が多いとメモリ不足の恐れがあるため、"
                "その場合は中止します\n"
                "・/etc/fstab に /swapfile の行を登録します\n\n"
                f"実行しますか？{dry_note}",
                parent=self.root,
            )
        if not confirmed:
            return
        self.busy = True
        self._update_buttons()
        self.progress.start(12)
        self.status_var.set("適用中… 管理者認証が表示されたら承認してください。")
        thread = threading.Thread(target=self._run_helper, args=(size,), daemon=True)
        thread.start()

    def _run_helper(self, size_bytes: int):
        size_mib = size_bytes // (1024 * 1024)
        command = helper_command(size_mib, self.dry_run)
        try:
            proc = subprocess.run(command, capture_output=True, text=True, timeout=900)
            code, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
        except FileNotFoundError:
            code, stdout, stderr = -1, "", "pkexec が見つかりません（policykit-1 が必要です）"
        except subprocess.TimeoutExpired:
            code, stdout, stderr = -1, "", "ヘルパーがタイムアウトしました"
        self.root.after(0, self._helper_finished, code, stdout, stderr)

    def _helper_finished(self, code: int, stdout: str, stderr: str):
        from tkinter import messagebox

        self.busy = False
        self.progress.stop()
        self.refresh(keep_selection=True)

        result = None
        for line in reversed(stdout.strip().splitlines()):
            try:
                result = json.loads(line)
                break
            except (ValueError, TypeError):
                continue

        if code in (126, 127) and not (result and result.get("ok")):
            # pkexec: 126 = not authorized / dialog dismissed, 127 = error.
            self.status_var.set("管理者認証がキャンセルされたため、変更しませんでした。")
            return
        if result and result.get("ok"):
            steps = "\n".join(f"・{s}" for s in result.get("steps", []))
            warnings = result.get("warnings", [])
            warn_text = ("\n\n注意:\n" + "\n".join(f"・{w}" for w in warnings)) if warnings else ""
            if result.get("dry_run"):
                self.status_var.set("ドライラン完了（何も変更していません）。")
                messagebox.showinfo(
                    "ドライラン結果",
                    f"実行計画:\n{steps}{warn_text}",
                    parent=self.root,
                )
            elif result.get("action") == "off":
                self.status_var.set(f"完了: {SWAPFILE_PATH} をオフにしました。")
                messagebox.showinfo(
                    "完了",
                    f"スワップファイルをオフにしました。\n\n{steps}{warn_text}",
                    parent=self.root,
                )
            else:
                self.status_var.set(
                    f"完了: {SWAPFILE_PATH} を {result.get('size_label', '')} に変更しました。"
                )
                messagebox.showinfo(
                    "完了",
                    f"スワップ容量を変更しました。\n\n{steps}{warn_text}",
                    parent=self.root,
                )
            return

        error = None
        if result and result.get("error"):
            error = result["error"]
        elif stderr.strip():
            error = stderr.strip().splitlines()[-1]
        else:
            error = f"ヘルパーが終了コード {code} で失敗しました。"
        self.status_var.set("失敗しました。元の状態への復旧を試みています（詳細はダイアログ）。")
        messagebox.showerror(
            "スワップ容量の変更に失敗しました",
            f"{error}\n\n"
            "失敗した場合は元のスワップへ可能な限り復旧します。"
            "現在の状態は画面の「現在のスワップ」で確認してください。",
            parent=self.root,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"{APP_NAME} ({APP_ID})")
    parser.add_argument("--check", action="store_true",
                        help="GUIを開かず、現在のスワップ状態をJSONで表示する")
    parser.add_argument("--dry-run", action="store_true",
                        help="適用時に実際には変更せず、実行計画だけ表示する")
    args = parser.parse_args(argv)

    if args.check:
        print(json.dumps(status_dict(), ensure_ascii=False, indent=2))
        return 0

    dry_run = args.dry_run or os.environ.get("SWAP_MANAGER_DRY_RUN") == "1"
    try:
        import tkinter as tk
    except ImportError:
        print("Tkinter が必要です: sudo apt install python3-tk", file=sys.stderr)
        return 1
    root = tk.Tk()
    SwapManagerApp(root, dry_run=dry_run)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
