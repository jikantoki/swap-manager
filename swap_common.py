"""Shared logic for スワップマネージャー (xyz.enoki.swapmanager).

Used by both the GUI (swap_manager.py, unprivileged) and the privileged
helper (swap_helper.py, run via pkexec).  Standard library only.

Nothing in this module changes system state; it only parses
/proc/swaps and /proc/meminfo and formats values.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

APP_ID = "xyz.enoki.swapmanager"
APP_NAME = "スワップマネージャー"
SWAPFILE_PATH = "/swapfile"
FSTAB_PATH = "/etc/fstab"
HELPER_INSTALLED_PATH = "/usr/lib/swap-manager/swap-helper"

MIB = 1024 * 1024
GIB = 1024 * MIB

# Selectable sizes.  Labels follow the user's wording
# (オフ/500MB/1GB/2GB/4GB、4GBが推奨); 0 means turning the managed swapfile off
# (swapoff + remove the fstab line + delete /swapfile).  The actual
# sizes are MiB/GiB based so they match what tools like
# `free -h` / `swapon --show` report.
SIZE_OPTIONS = (
    ("オフ", 0),
    ("500MB", 500 * MIB),
    ("1GB", 1 * GIB),
    ("2GB", 2 * GIB),
    ("4GB（推奨）", 4 * GIB),
)
ALLOWED_SIZES_BYTES = tuple(size for _label, size in SIZE_OPTIONS)
ALLOWED_SIZES_MIB = tuple(size // MIB for _label, size in SIZE_OPTIONS)


def size_label(size_bytes: int) -> str:
    for label, size in SIZE_OPTIONS:
        if size == size_bytes:
            return label
    return format_bytes(size_bytes)


def format_bytes(num: float) -> str:
    """Human readable size, e.g. 500 MiB -> '500 MiB'."""
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    value = float(num)
    for unit in units:
        if abs(value) < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} B"
            text = f"{value:.1f}".rstrip("0").rstrip(".")
            return f"{text} {unit}"
        value /= 1024.0
    return f"{value:.1f} TiB"  # pragma: no cover


@dataclass
class SwapEntry:
    path: str
    raw_type: str  # value from /proc/swaps: "file" or "partition"
    size_bytes: int
    used_bytes: int
    priority: int = -1

    @property
    def kind(self) -> str:
        """'swapfile' | 'partition' | 'zram'"""
        base = os.path.basename(self.path)
        if base.startswith("zram"):
            return "zram"
        if self.raw_type == "file":
            return "swapfile"
        return "partition"

    @property
    def kind_label(self) -> str:
        return {
            "swapfile": "スワップファイル",
            "partition": "パーティション",
            "zram": "zram",
        }[self.kind]

    @property
    def used_ratio(self) -> float:
        if self.size_bytes <= 0:
            return 0.0
        return min(1.0, self.used_bytes / self.size_bytes)

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "type": self.raw_type,
            "kind": self.kind,
            "kind_label": self.kind_label,
            "size_bytes": self.size_bytes,
            "used_bytes": self.used_bytes,
            "priority": self.priority,
        }


def parse_proc_swaps(text: str) -> list[SwapEntry]:
    """Parse /proc/swaps content.  Sizes there are in KiB."""
    entries: list[SwapEntry] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("Filename"):
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        path, raw_type = parts[0], parts[1]
        try:
            size_kib = int(parts[2])
            used_kib = int(parts[3])
            priority = int(parts[4]) if len(parts) > 4 else -1
        except ValueError:
            continue
        entries.append(
            SwapEntry(
                path=path,
                raw_type=raw_type,
                size_bytes=size_kib * 1024,
                used_bytes=used_kib * 1024,
                priority=priority,
            )
        )
    return entries


def read_swaps(proc_swaps_path: str = "/proc/swaps") -> list[SwapEntry]:
    try:
        with open(proc_swaps_path, "r", encoding="utf-8", errors="replace") as fh:
            return parse_proc_swaps(fh.read())
    except OSError:
        return []


def parse_meminfo(text: str) -> dict[str, int]:
    """Parse /proc/meminfo into {key: bytes} (values there are in KiB)."""
    result: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parts = rest.split()
        if not parts:
            continue
        try:
            value = int(parts[0])
        except ValueError:
            continue
        if len(parts) > 1 and parts[1] == "kB":
            value *= 1024
        result[key.strip()] = value
    return result


def read_meminfo(meminfo_path: str = "/proc/meminfo") -> dict[str, int]:
    try:
        with open(meminfo_path, "r", encoding="utf-8", errors="replace") as fh:
            return parse_meminfo(fh.read())
    except OSError:
        return {}


def classify_state(entries: list[SwapEntry], swapfile_path: str = SWAPFILE_PATH) -> dict:
    """Summarise what the GUI / helper may do with the current setup.

    Rules (per specification):
    - If the only swap is a partition, do not resize: warn only.
      (Resizing a partition safely is out of scope for this app.)
    - A swapfile at SWAPFILE_PATH can be recreated at a new size.
    - zram alone does not block creating a swapfile next to it.
    - No swap at all: a new swapfile can be created.
    - Turning off (size 0) only ever targets the managed swapfile.
      Partition/zram swap is never disabled by this app, so with only
      partition/zram (and no managed swapfile) there is nothing to
      turn off.  Note the helper additionally treats an existing but
      inactive /swapfile file (or a leftover fstab line) as an off
      target; this summary only sees active entries.
    """
    kinds = {e.kind for e in entries}
    managed = next(
        (e for e in entries if e.kind == "swapfile" and e.path == swapfile_path),
        None,
    )
    other_swapfiles = [
        e for e in entries if e.kind == "swapfile" and e.path != swapfile_path
    ]
    partition_only = bool(entries) and kinds == {"partition"}
    has_partition = "partition" in kinds
    # A partition exists and there is no managed swapfile to resize:
    # creating a swapfile in addition would silently change the setup
    # the user asked us not to touch, so block and warn.
    blocked_by_partition = has_partition and managed is None
    return {
        "entries": entries,
        "managed_swapfile": managed,
        "other_swapfiles": other_swapfiles,
        "partition_only": partition_only,
        "has_partition": has_partition,
        "blocked_by_partition": blocked_by_partition,
        "can_apply": not blocked_by_partition,
        "can_turn_off": managed is not None,
        "has_managed_swapfile": managed is not None,
        "total_size_bytes": sum(e.size_bytes for e in entries),
        "total_used_bytes": sum(e.used_bytes for e in entries),
    }
