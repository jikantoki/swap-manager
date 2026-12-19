"""Tests for スワップマネージャー.

Everything runs against temporary directories and a fake command runner.
The real swap, /swapfile and /etc/fstab are never touched.
"""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import swap_common as common
import swap_helper as helper
import swap_manager as manager

MIB = common.MIB


class FakeRunner:
    """Simulates fallocate/dd/mkswap/swapoff/swapon/chattr on temp files."""

    def __init__(self, fail_on=(), fallocate_fails=False):
        self.calls = []
        self.fail_on = set(fail_on)  # command names that should fail
        self.fallocate_fails = fallocate_fails
        self.active = set()

    def __call__(self, argv):
        self.calls.append(list(argv))
        cmd = argv[0]
        if cmd in self.fail_on:
            return 1, "", f"{cmd}: simulated failure"
        if cmd == "fallocate":
            if self.fallocate_fails:
                return 1, "", "fallocate: Operation not supported"
            size = int(argv[2])
            with open(argv[3], "r+b") as fh:
                fh.truncate(size)
        elif cmd == "dd":
            of = next(a[3:] for a in argv if a.startswith("of="))
            count = int(next(a[6:] for a in argv if a.startswith("count=")))
            with open(of, "r+b") as fh:
                fh.truncate(count * MIB)
        elif cmd == "mkswap":
            if os.path.getsize(argv[1]) == 0:
                return 1, "", "mkswap: empty file"
        elif cmd == "swapoff":
            self.active.discard(argv[1])
        elif cmd == "swapon":
            if not os.path.exists(argv[1]):
                return 1, "", "swapon: no such file"
            self.active.add(argv[1])
        elif cmd == "chattr":
            pass
        else:  # pragma: no cover
            return 1, "", f"unknown command {cmd}"
        return 0, "", ""


def swaps_text(rows):
    lines = ["Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority"]
    for path, typ, size_kib, used_kib in rows:
        lines.append(f"{path}\t\t\t\t{typ}\t\t{size_kib}\t\t{used_kib}\t\t-2")
    return "\n".join(lines) + "\n"


class ParseTest(unittest.TestCase):
    def test_parse_and_kinds(self):
        entries = common.parse_proc_swaps(swaps_text([
            ("/swapfile", "file", 1048572, 12345),
            ("/dev/sda2", "partition", 2097148, 0),
            ("/dev/zram0", "partition", 524284, 100),
        ]))
        self.assertEqual([e.kind for e in entries],
                         ["swapfile", "partition", "zram"])
        self.assertEqual(entries[0].size_bytes, 1048572 * 1024)
        self.assertEqual(entries[0].kind_label, "スワップファイル")

    def test_empty(self):
        self.assertEqual(common.parse_proc_swaps(swaps_text([])), [])

    def test_format_bytes(self):
        self.assertEqual(common.format_bytes(500 * MIB), "500 MiB")
        self.assertEqual(common.format_bytes(2 * common.GIB), "2 GiB")

    def test_classify_partition_only_blocks(self):
        entries = common.parse_proc_swaps(
            swaps_text([("/dev/sda2", "partition", 2097148, 0)]))
        state = common.classify_state(entries)
        self.assertTrue(state["partition_only"])
        self.assertFalse(state["can_apply"])

    def test_classify_zram_only_allows(self):
        entries = common.parse_proc_swaps(
            swaps_text([("/dev/zram0", "partition", 524284, 0)]))
        self.assertTrue(common.classify_state(entries)["can_apply"])

    def test_classify_swapfile_allows(self):
        entries = common.parse_proc_swaps(
            swaps_text([("/swapfile", "file", 1048572, 0),
                        ("/dev/sda2", "partition", 2097148, 0)]))
        state = common.classify_state(entries)
        self.assertTrue(state["can_apply"])
        self.assertIsNotNone(state["managed_swapfile"])


class FstabTest(unittest.TestCase):
    def test_ensure_adds_line_and_keeps_others(self):
        original = (
            "# comment\n"
            "UUID=abc / ext4 defaults 0 1\n"
            "/dev/sda2 none swap sw 0 0\n"
        )
        result = helper.ensure_fstab_content(original, "/swapfile")
        self.assertIn("UUID=abc / ext4 defaults 0 1", result)
        self.assertIn("/dev/sda2 none swap sw 0 0", result)
        self.assertEqual(result.count("/swapfile none swap sw 0 0"), 1)

    def test_ensure_replaces_existing_and_dedupes(self):
        original = (
            "/swapfile none swap sw 0 0\n"
            "/swapfile  none  swap  defaults  0  0\n"
            "#/swapfile none swap sw 0 0\n"
        )
        result = helper.ensure_fstab_content(original, "/swapfile")
        active = [l for l in result.splitlines()
                  if l.startswith("/swapfile ") and not l.startswith("#")]
        self.assertEqual(active, ["/swapfile none swap sw 0 0"])
        self.assertIn("#/swapfile", result)  # comment preserved


    def test_remove_line_keeps_others_and_comments(self):
        original = (
            "# comment\n"
            "UUID=abc / ext4 defaults 0 1\n"
            "/swapfile none swap sw 0 0\n"
            "/dev/sda2 none swap sw 0 0\n"
            "#/swapfile none swap sw 0 0\n"
            "/swapfile  none  swap  defaults  0  0\n"
        )
        result = helper.remove_fstab_content(original, "/swapfile")
        self.assertIn("UUID=abc / ext4 defaults 0 1", result)
        self.assertIn("/dev/sda2 none swap sw 0 0", result)
        self.assertIn("#/swapfile", result)
        active = [l for l in result.splitlines()
                  if l.startswith("/swapfile ") and not l.startswith("#")]
        self.assertEqual(active, [])
        self.assertTrue(helper.fstab_has_swapfile_line(original, "/swapfile"))
        self.assertFalse(helper.fstab_has_swapfile_line(result, "/swapfile"))


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.swapfile = os.path.join(self.dir, "swapfile")
        self.fstab = os.path.join(self.dir, "fstab")
        self.proc_swaps = os.path.join(self.dir, "swaps")
        self.meminfo = os.path.join(self.dir, "meminfo")
        self.mounts = os.path.join(self.dir, "mounts")
        with open(self.fstab, "w") as fh:
            fh.write("UUID=abc / ext4 defaults 0 1\n")
        with open(self.meminfo, "w") as fh:
            fh.write("MemTotal:       16384000 kB\nMemAvailable:   8192000 kB\n")
        with open(self.mounts, "w") as fh:
            fh.write(f"/dev/sda1 {self.dir} ext4 rw 0 0\n")

    def tearDown(self):
        self.tmp.cleanup()

    def write_swaps(self, rows):
        with open(self.proc_swaps, "w") as fh:
            fh.write(swaps_text(rows))

    def apply(self, size_mib=1024, runner=None, **kw):
        return helper.apply_swap(
            size_mib * MIB,
            swapfile_path=self.swapfile,
            fstab_path=self.fstab,
            proc_swaps_path=self.proc_swaps,
            meminfo_path=self.meminfo,
            mounts_path=self.mounts,
            runner=runner or FakeRunner(),
            free_bytes=100 * common.GIB,
            require_root=False,
            **kw,
        )

    def test_create_new_swapfile(self):
        self.write_swaps([])
        runner = FakeRunner()
        result = self.apply(500, runner)
        self.assertTrue(result["ok"])
        self.assertEqual(os.path.getsize(self.swapfile), 500 * MIB)
        self.assertEqual(stat.S_IMODE(os.stat(self.swapfile).st_mode), 0o600)
        cmds = [c[0] for c in runner.calls]
        self.assertEqual(cmds, ["fallocate", "mkswap", "swapon"])
        with open(self.fstab) as fh:
            self.assertIn(f"{self.swapfile} none swap sw 0 0", fh.read())
        self.assertTrue(os.path.exists(self.fstab + ".swap-manager.bak"))
        self.assertFalse(os.path.lexists(self.swapfile + ".new"))
        self.assertFalse(os.path.lexists(self.swapfile + ".old"))

    def test_resize_existing_active_swapfile(self):
        with open(self.swapfile, "wb") as fh:
            fh.truncate(500 * MIB)
        os.chmod(self.swapfile, 0o600)
        self.write_swaps([(self.swapfile, "file", 511996, 1024)])
        runner = FakeRunner()
        result = self.apply(2048, runner)
        self.assertTrue(result["ok"])
        self.assertEqual(os.path.getsize(self.swapfile), 2048 * MIB)
        cmds = [c[0] for c in runner.calls]
        self.assertEqual(cmds, ["fallocate", "mkswap", "swapoff", "swapon"])
        self.assertFalse(os.path.lexists(self.swapfile + ".old"))

    def test_partition_only_refused(self):
        self.write_swaps([("/dev/sda2", "partition", 2097148, 0)])
        with self.assertRaises(helper.HelperError):
            self.apply(1024)
        self.assertFalse(os.path.exists(self.swapfile))

    def test_disallowed_size_refused(self):
        self.write_swaps([])
        with self.assertRaises(helper.HelperError):
            self.apply(777)

    def test_insufficient_free_space_refused(self):
        self.write_swaps([])
        with self.assertRaises(helper.HelperError):
            helper.apply_swap(
                4096 * MIB,
                swapfile_path=self.swapfile, fstab_path=self.fstab,
                proc_swaps_path=self.proc_swaps, meminfo_path=self.meminfo,
                mounts_path=self.mounts, runner=FakeRunner(),
                free_bytes=100 * MIB, require_root=False,
            )

    def test_swap_used_over_memavailable_refused(self):
        with open(self.swapfile, "wb") as fh:
            fh.truncate(500 * MIB)
        # used 400 MiB, MemAvailable ~8 GiB in setUp -> shrink meminfo
        with open(self.meminfo, "w") as fh:
            fh.write("MemAvailable:     102400 kB\n")
        self.write_swaps([(self.swapfile, "file", 511996, 409600)])
        with self.assertRaises(helper.HelperError):
            self.apply(1024)

    def test_fallocate_fallback_to_dd(self):
        self.write_swaps([])
        runner = FakeRunner(fallocate_fails=True)
        result = self.apply(500, runner)
        self.assertTrue(result["ok"])
        self.assertEqual(os.path.getsize(self.swapfile), 500 * MIB)
        self.assertIn("dd", [c[0] for c in runner.calls])

    def test_mkswap_failure_keeps_old(self):
        with open(self.swapfile, "wb") as fh:
            fh.truncate(500 * MIB)
        self.write_swaps([(self.swapfile, "file", 511996, 0)])
        runner = FakeRunner(fail_on={"mkswap"})
        with self.assertRaises(helper.HelperError):
            self.apply(1024, runner)
        self.assertEqual(os.path.getsize(self.swapfile), 500 * MIB)
        self.assertFalse(os.path.lexists(self.swapfile + ".new"))
        self.assertNotIn("swapoff", [c[0] for c in runner.calls])

    def test_swapoff_failure_keeps_old(self):
        with open(self.swapfile, "wb") as fh:
            fh.truncate(500 * MIB)
        self.write_swaps([(self.swapfile, "file", 511996, 0)])
        runner = FakeRunner(fail_on={"swapoff"})
        with self.assertRaises(helper.HelperError):
            self.apply(1024, runner)
        self.assertEqual(os.path.getsize(self.swapfile), 500 * MIB)
        self.assertFalse(os.path.lexists(self.swapfile + ".new"))

    def test_swapon_failure_restores_old(self):
        with open(self.swapfile, "wb") as fh:
            fh.truncate(500 * MIB)
        self.write_swaps([(self.swapfile, "file", 511996, 0)])

        class FailFirstSwapon(FakeRunner):
            def __call__(self, argv):
                if argv[0] == "swapon" and not getattr(self, "_failed", False):
                    self._failed = True
                    self.calls.append(list(argv))
                    return 1, "", "swapon: simulated failure"
                return super().__call__(argv)

        runner = FailFirstSwapon()
        with self.assertRaises(helper.HelperError):
            self.apply(1024, runner)
        # old file restored at original size and re-enabled
        self.assertEqual(os.path.getsize(self.swapfile), 500 * MIB)
        self.assertIn(self.swapfile, runner.active)
        self.assertFalse(os.path.lexists(self.swapfile + ".old"))

    def test_leftover_new_refused(self):
        self.write_swaps([])
        open(self.swapfile + ".new", "w").close()
        with self.assertRaises(helper.HelperError):
            self.apply(500)

    def test_symlink_refused(self):
        self.write_swaps([])
        target = os.path.join(self.dir, "elsewhere")
        open(target, "w").close()
        os.symlink(target, self.swapfile)
        with self.assertRaises(helper.HelperError):
            self.apply(500)

    def test_dry_run_changes_nothing(self):
        self.write_swaps([])
        runner = FakeRunner()
        result = self.apply(1024, runner, dry_run=True)
        self.assertTrue(result["ok"])
        self.assertTrue(result["dry_run"])
        self.assertEqual(runner.calls, [])
        self.assertFalse(os.path.exists(self.swapfile))
        with open(self.fstab) as fh:
            self.assertNotIn("swapfile", fh.read())

    # --- オフ (size 0) ---------------------------------------------------
    def test_size_options_include_off(self):
        self.assertEqual(common.SIZE_OPTIONS[0], ("オフ", 0))
        self.assertEqual(common.size_label(0), "オフ")
        self.assertIn(0, common.ALLOWED_SIZES_MIB)

    def test_turn_off_active_swapfile(self):
        with open(self.swapfile, "wb") as fh:
            fh.truncate(500 * MIB)
        with open(self.fstab, "w") as fh:
            fh.write("UUID=abc / ext4 defaults 0 1\n"
                     f"{self.swapfile} none swap sw 0 0\n"
                     "/dev/sda2 none swap sw 0 0\n")
        self.write_swaps([(self.swapfile, "file", 511996, 1024)])
        runner = FakeRunner()
        runner.active.add(self.swapfile)
        result = self.apply(0, runner)
        self.assertTrue(result["ok"])
        self.assertEqual(result["action"], "off")
        self.assertEqual(result["size_label"], "オフ")
        self.assertFalse(os.path.exists(self.swapfile))
        self.assertFalse(os.path.lexists(self.swapfile + ".old"))
        self.assertEqual([c[0] for c in runner.calls], ["swapoff"])
        with open(self.fstab) as fh:
            content = fh.read()
        self.assertNotIn(f"{self.swapfile} none", content)
        self.assertIn("/dev/sda2 none swap sw 0 0", content)
        with open(self.fstab + ".swap-manager.bak") as fh:
            self.assertIn(f"{self.swapfile} none swap sw 0 0", fh.read())

    def test_turn_off_inactive_file_and_fstab_line(self):
        with open(self.swapfile, "wb") as fh:
            fh.truncate(500 * MIB)
        with open(self.fstab, "a") as fh:
            fh.write(f"{self.swapfile} none swap sw 0 0\n")
        self.write_swaps([])
        runner = FakeRunner()
        result = self.apply(0, runner)
        self.assertTrue(result["ok"])
        self.assertFalse(os.path.exists(self.swapfile))
        self.assertEqual(runner.calls, [])  # no swapoff needed
        with open(self.fstab) as fh:
            self.assertNotIn("swapfile", fh.read())

    def test_turn_off_fstab_line_only(self):
        with open(self.fstab, "a") as fh:
            fh.write(f"{self.swapfile} none swap sw 0 0\n")
        self.write_swaps([])
        result = self.apply(0)
        self.assertTrue(result["ok"])
        with open(self.fstab) as fh:
            self.assertNotIn("swapfile", fh.read())

    def test_turn_off_partition_only_refused_and_untouched(self):
        self.write_swaps([("/dev/sda2", "partition", 2097148, 0)])
        runner = FakeRunner()
        with self.assertRaises(helper.HelperError) as ctx:
            self.apply(0, runner)
        self.assertIn("オフにする対象", str(ctx.exception))
        self.assertEqual(runner.calls, [])  # partition never swapoff'd

    def test_turn_off_zram_only_refused_and_untouched(self):
        self.write_swaps([("/dev/zram0", "partition", 524284, 0)])
        runner = FakeRunner()
        with self.assertRaises(helper.HelperError) as ctx:
            self.apply(0, runner)
        self.assertIn("無効化しません", str(ctx.exception))
        self.assertEqual(runner.calls, [])

    def test_turn_off_when_already_off_refused(self):
        self.write_swaps([])
        with self.assertRaises(helper.HelperError) as ctx:
            self.apply(0)
        self.assertIn("すでにオフ", str(ctx.exception))

    def test_turn_off_used_over_memavailable_refused(self):
        with open(self.swapfile, "wb") as fh:
            fh.truncate(500 * MIB)
        with open(self.meminfo, "w") as fh:
            fh.write("MemAvailable:     102400 kB\n")
        self.write_swaps([(self.swapfile, "file", 511996, 409600)])
        runner = FakeRunner()
        with self.assertRaises(helper.HelperError):
            self.apply(0, runner)
        self.assertTrue(os.path.exists(self.swapfile))
        self.assertEqual(runner.calls, [])

    def test_turn_off_swapoff_failure_keeps_everything(self):
        with open(self.swapfile, "wb") as fh:
            fh.truncate(500 * MIB)
        with open(self.fstab, "a") as fh:
            fh.write(f"{self.swapfile} none swap sw 0 0\n")
        self.write_swaps([(self.swapfile, "file", 511996, 0)])
        runner = FakeRunner(fail_on={"swapoff"})
        with self.assertRaises(helper.HelperError):
            self.apply(0, runner)
        self.assertEqual(os.path.getsize(self.swapfile), 500 * MIB)
        with open(self.fstab) as fh:
            self.assertIn(f"{self.swapfile} none swap sw 0 0", fh.read())

    def test_turn_off_unreadable_fstab_refused_before_change(self):
        with open(self.swapfile, "wb") as fh:
            fh.truncate(500 * MIB)
        self.write_swaps([(self.swapfile, "file", 511996, 0)])
        runner = FakeRunner()
        runner.active.add(self.swapfile)
        # fstab as a directory: reading it fails before anything changes.
        fstab_dir = os.path.join(self.dir, "fstab-dir")
        os.mkdir(fstab_dir)
        with self.assertRaises(helper.HelperError):
            helper.apply_swap(
                0, swapfile_path=self.swapfile, fstab_path=fstab_dir,
                proc_swaps_path=self.proc_swaps, meminfo_path=self.meminfo,
                mounts_path=self.mounts, runner=runner,
                free_bytes=100 * common.GIB, require_root=False,
            )
        self.assertEqual(os.path.getsize(self.swapfile), 500 * MIB)
        self.assertIn(self.swapfile, runner.active)
        self.assertEqual(runner.calls, [])

    def test_turn_off_delete_failure_restores(self):
        # Simulate unlink(.old) failing after fstab was already updated:
        # fstab content, the file, and the active state must be restored.
        from unittest import mock
        with open(self.swapfile, "wb") as fh:
            fh.truncate(500 * MIB)
        with open(self.fstab, "a") as fh:
            fh.write(f"{self.swapfile} none swap sw 0 0\n")
        self.write_swaps([(self.swapfile, "file", 511996, 0)])
        runner = FakeRunner()
        runner.active.add(self.swapfile)
        real_unlink = os.unlink
        def flaky_unlink(path, *a, **kw):
            if str(path).endswith(".old"):
                raise OSError("simulated unlink failure")
            return real_unlink(path, *a, **kw)
        with mock.patch.object(helper.os, "unlink", flaky_unlink):
            with self.assertRaises(helper.HelperError):
                self.apply(0, runner)
        self.assertEqual(os.path.getsize(self.swapfile), 500 * MIB)
        self.assertFalse(os.path.lexists(self.swapfile + ".old"))
        self.assertIn(self.swapfile, runner.active)
        with open(self.fstab) as fh:
            self.assertIn(f"{self.swapfile} none swap sw 0 0", fh.read())

    def test_turn_off_dry_run_changes_nothing(self):
        with open(self.swapfile, "wb") as fh:
            fh.truncate(500 * MIB)
        with open(self.fstab, "a") as fh:
            fh.write(f"{self.swapfile} none swap sw 0 0\n")
        self.write_swaps([(self.swapfile, "file", 511996, 0)])
        runner = FakeRunner()
        result = self.apply(0, runner, dry_run=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["action"], "off")
        self.assertTrue(any("swapoff" in s for s in result["steps"]))
        self.assertTrue(any("削除" in s for s in result["steps"]))
        self.assertEqual(runner.calls, [])
        self.assertTrue(os.path.exists(self.swapfile))
        with open(self.fstab) as fh:
            self.assertIn("swapfile", fh.read())



class CliTest(unittest.TestCase):
    def run_cli(self, *args):
        here = os.path.join(os.path.dirname(__file__), "..")
        return subprocess.run(
            [sys.executable, os.path.join(here, "swap_helper.py"), *args],
            capture_output=True, text=True, timeout=30,
        )

    def test_helper_dry_run_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc_swaps = os.path.join(tmp, "swaps")
            with open(proc_swaps, "w") as fh:
                fh.write(swaps_text([]))
            mounts = os.path.join(tmp, "mounts")
            with open(mounts, "w") as fh:
                fh.write(f"/dev/sda1 {tmp} ext4 rw 0 0\n")
            proc = self.run_cli(
                "--size-mib", "1024", "--dry-run",
                "--swapfile", os.path.join(tmp, "swapfile"),
                "--fstab", os.path.join(tmp, "fstab"),
                "--proc-swaps", proc_swaps,
                "--mounts", mounts,
                "--free-mib", "102400",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            result = json.loads(proc.stdout)
            self.assertTrue(result["ok"])
            self.assertFalse(os.path.exists(os.path.join(tmp, "swapfile")))

    def test_helper_path_override_without_dry_run_refused(self):
        proc = self.run_cli("--size-mib", "1024", "--swapfile", "/tmp/evil")
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(json.loads(proc.stdout)["ok"])

    def test_manager_check_cli(self):
        here = os.path.join(os.path.dirname(__file__), "..")
        proc = subprocess.run(
            [sys.executable, os.path.join(here, "swap_manager.py"), "--check"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["app_id"], "xyz.enoki.swapmanager")
        self.assertIn("entries", result)

    def test_helper_off_dry_run_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            swapfile = os.path.join(tmp, "swapfile")
            with open(swapfile, "wb") as fh:
                fh.truncate(500 * MIB)
            proc_swaps = os.path.join(tmp, "swaps")
            with open(proc_swaps, "w") as fh:
                fh.write(swaps_text([(swapfile, "file", 511996, 0)]))
            mounts = os.path.join(tmp, "mounts")
            with open(mounts, "w") as fh:
                fh.write(f"/dev/sda1 {tmp} ext4 rw 0 0\n")
            proc = self.run_cli(
                "--size-mib", "0", "--dry-run",
                "--swapfile", swapfile,
                "--fstab", os.path.join(tmp, "fstab"),
                "--proc-swaps", proc_swaps,
                "--mounts", mounts,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            result = json.loads(proc.stdout)
            self.assertTrue(result["ok"])
            self.assertEqual(result["action"], "off")
            self.assertTrue(os.path.exists(swapfile))

    def test_helper_command_off(self):
        cmd = manager.helper_command(0, dry_run=True)
        self.assertIn("0", cmd)
        self.assertNotIn("pkexec", cmd)

    def test_helper_command_dry_run_has_no_pkexec(self):
        cmd = manager.helper_command(1024, dry_run=True)
        self.assertNotIn("pkexec", cmd)
        self.assertIn("--dry-run", cmd)


class WebUiTests(unittest.TestCase):
    """New web UI backend: helper result parsing, theme settings, local API."""

    def test_parse_helper_output_ok(self):
        r = manager.parse_helper_output(0, '{"ok": true, "action": "resize", "steps": ["a"]}\n', "")
        self.assertTrue(r["ok"])
        self.assertEqual(r["steps"], ["a"])

    def test_parse_helper_output_cancelled(self):
        r = manager.parse_helper_output(126, "", "")
        self.assertFalse(r["ok"])
        self.assertTrue(r["cancelled"])

    def test_parse_helper_output_error(self):
        r = manager.parse_helper_output(1, '{"ok": false, "error": "boom"}', "")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "boom")
        r = manager.parse_helper_output(1, "", "trace\nlast line")
        self.assertEqual(r["error"], "last line")

    def test_theme_settings_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = tmp
            try:
                self.assertEqual(manager.load_settings()["theme"], "system")
                manager.save_settings({"theme": "dark"})
                self.assertEqual(manager.load_settings()["theme"], "dark")
                with open(manager.settings_path(), "w") as fh:
                    fh.write('{"theme": "neon"}')
                self.assertEqual(manager.load_settings()["theme"], "system")
            finally:
                if old is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old

    def test_local_api(self):
        import urllib.error
        import urllib.request

        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = tmp
            httpd, url = manager.start_server(0, dry_run=True)
            try:
                base = url.split("/?")[0]
                token = url.split("token=")[1]

                def call(path, body=None, tok=token):
                    data = None if body is None else json.dumps(body).encode()
                    req = urllib.request.Request(base + path, data=data, headers={
                        "X-Swap-Token": tok, "Content-Type": "application/json"})
                    try:
                        with urllib.request.urlopen(req, timeout=10) as res:
                            return res.status, json.loads(res.read() or b"{}")
                    except urllib.error.HTTPError as err:
                        return err.code, None

                self.assertEqual(call("/api/status", tok="wrong")[0], 403)
                code, st = call("/api/status")
                self.assertEqual(code, 200)
                self.assertTrue(st["app"]["dry_run"])
                self.assertEqual([o["size_mib"] for o in st["options"]], [0, 500, 1024, 2048, 4096])
                self.assertEqual(st["theme"], "system")
                self.assertEqual(call("/api/theme", {"theme": "neon"})[0], 400)
                self.assertEqual(call("/api/theme", {"theme": "light"})[0], 200)
                self.assertEqual(call("/api/status")[1]["theme"], "light")
                self.assertEqual(call("/api/apply", {"size_mib": 3000})[0], 400)
                self.assertEqual(call("/api/apply", {"size_mib": True})[0], 400)
                with urllib.request.urlopen(url, timeout=10) as res:
                    self.assertIn(b'data-theme="light"', res.read())
            finally:
                httpd.shutdown()
                httpd.server_close()
                if old is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old


if __name__ == "__main__":
    unittest.main()
