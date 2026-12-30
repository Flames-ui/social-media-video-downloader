"""Lightweight resource monitoring (memory and disk) for small hosts such as Render Free.

No extra dependencies: reads /proc and cgroup files directly (Linux), with safe fallbacks elsewhere.

Memory is measured as the resident set size (RSS) of this process plus the RSS of every media
subprocess the app started and still tracks (FFmpeg/FFprobe). That is the memory the kernel's OOM
killer accounts to the container, without the page cache that cgroup ``memory.current`` also counts
(downloads fill the page cache, which the kernel reclaims on its own and which is not a reason to
refuse work).
"""
from __future__ import annotations

import logging
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

log = logging.getLogger("mtrends.resources")

_PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
FALLBACK_LIMIT_BYTES = 512 * 1024 * 1024  # Render Free instance size


def _read(path: str) -> Optional[str]:
    try:
        with open(path, "r") as fh:
            return fh.read().strip()
    except OSError:
        return None


def pid_rss_bytes(pid: int | str = "self") -> int:
    """Resident memory of one process in bytes (0 if it is gone or unreadable)."""
    raw = _read(f"/proc/{pid}/statm")
    if raw:
        try:
            return int(raw.split()[1]) * _PAGE
        except (IndexError, ValueError):
            return 0
    if pid == "self":  # non-Linux fallback: peak RSS (KiB on Linux, bytes on macOS)
        try:
            import resource
            r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            return r if r > 1 << 32 else r * 1024
        except Exception:  # pragma: no cover
            return 0
    return 0


def cgroup_memory() -> tuple[Optional[int], Optional[int]]:
    """(current, limit) of the container's memory cgroup in bytes, or None when unknown/unlimited."""
    cur = _read("/sys/fs/cgroup/memory.current")
    lim = _read("/sys/fs/cgroup/memory.max")
    if cur is None:  # cgroup v1
        cur = _read("/sys/fs/cgroup/memory/memory.usage_in_bytes")
        lim = _read("/sys/fs/cgroup/memory/memory.limit_in_bytes")

    def num(v: Optional[str]) -> Optional[int]:
        if not v or v == "max":
            return None
        try:
            n = int(v)
        except ValueError:
            return None
        return n if 0 < n < 1 << 60 else None  # v1 reports "unlimited" as a huge number
    return num(cur), num(lim)


def detect_limit_bytes(configured_mb: int) -> tuple[int, str]:
    """Memory budget: MEMORY_LIMIT_MB if set, else the cgroup limit, else 512 MB."""
    if configured_mb > 0:
        return configured_mb * 1024 * 1024, "MEMORY_LIMIT_MB"
    _, lim = cgroup_memory()
    if lim:
        return lim, "cgroup"
    return FALLBACK_LIMIT_BYTES, "default"


@dataclass
class MemorySnapshot:
    process_bytes: int
    children_bytes: int
    limit_bytes: int
    limit_source: str
    soft_bytes: int
    hard_bytes: int
    cgroup_current_bytes: Optional[int]
    taken_at: float

    @property
    def used_bytes(self) -> int:
        return self.process_bytes + self.children_bytes

    @property
    def level(self) -> str:
        if self.used_bytes >= self.hard_bytes:
            return "critical"
        if self.used_bytes >= self.soft_bytes:
            return "high"
        return "ok"

    def to_dict(self) -> dict:
        mb = 1024 * 1024
        return {
            "process_mb": round(self.process_bytes / mb, 1),
            "children_mb": round(self.children_bytes / mb, 1),
            "used_mb": round(self.used_bytes / mb, 1),
            "limit_mb": round(self.limit_bytes / mb, 1),
            "limit_source": self.limit_source,
            "soft_threshold_mb": round(self.soft_bytes / mb, 1),
            "hard_threshold_mb": round(self.hard_bytes / mb, 1),
            "cgroup_current_mb": round(self.cgroup_current_bytes / mb, 1) if self.cgroup_current_bytes else None,
            "level": self.level,
        }


def memory_snapshot(*, configured_limit_mb: int, soft_percent: int, hard_percent: int,
                    child_pids: Iterable[int] = ()) -> MemorySnapshot:
    limit, source = detect_limit_bytes(configured_limit_mb)
    children = sum(pid_rss_bytes(p) for p in child_pids)
    cur, _ = cgroup_memory()
    return MemorySnapshot(process_bytes=pid_rss_bytes("self"), children_bytes=children, limit_bytes=limit,
                          limit_source=source, soft_bytes=limit * soft_percent // 100, hard_bytes=limit * hard_percent // 100,
                          cgroup_current_bytes=cur, taken_at=time.time())


def disk_free_bytes(path: Path) -> int:
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return 0


def dir_size_bytes(path: Path, cap: int = 100_000) -> int:
    """Total size of the files under path (bounded walk; symlinks are not followed)."""
    total, seen = 0, 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for f in files:
            seen += 1
            if seen > cap:
                return total
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total
