"""One reading of every process, with the parent, CPU time, path and command line.

On Windows the counters come from the kernel's one-call process table
(``win_probe``) and only the path and command line are read per process; macOS and
Linux read everything through psutil. A field that could not be read is ``None``.
The command line stays inside the hub: callers derive an owner and a short label
from it and never return it.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

import psutil

from src.health.probes import win_probe

logger = logging.getLogger(__name__)

_MB = 1024 ** 2
_FILETIME_EPOCH_S = 11_644_473_600  # seconds from 1601, where a FILETIME starts, to 1970
_SAME_START_S = 0.01  # the kernel table and psutil round one start time differently
_PSUTIL_COUNTERS = ["pid", "ppid", "name", "create_time", "num_fds", "num_threads", "memory_info", "cpu_times"]
_PSUTIL_COMMANDS = ["exe", "cmdline"]


def _windows_counters() -> List[Dict[str, Any]]:
    return [{
        "pid": r["pid"], "ppid": r["ppid"], "name": r["name"],
        "started_at": int(r["create_time"]) / 1e7 - _FILETIME_EPOCH_S if r["create_time"] else 0.0,
        "memory_mb": round(int(r["private_bytes"]) / _MB, 1),
        "handles": r["handles"], "threads": r["threads"], "cpu_time_s": r["cpu_time_s"],
        "read_bytes": r["read_bytes"], "write_bytes": r["write_bytes"],
    } for r in win_probe.process_table()]


def _path_and_command(pid: int) -> Tuple[Optional[str], Optional[List[str]]]:
    """``(exe, args)`` of whatever holds ``pid`` now, each ``None`` when unreadable."""
    exe: Optional[str] = None
    try:
        proc = psutil.Process(pid)
        exe = proc.exe() or None
    except (psutil.Error, OSError):
        return None, None
    try:
        return exe, proc.cmdline() or None
    except (psutil.Error, OSError):
        return exe, None


def _posix_rows(commands: bool) -> List[Dict[str, Any]]:
    out = []
    for proc in psutil.process_iter(_PSUTIL_COUNTERS + (_PSUTIL_COMMANDS if commands else []), ad_value=None):
        info = proc.info
        mem, cpu = info["memory_info"], info["cpu_times"]
        out.append({
            "pid": info["pid"], "ppid": info["ppid"], "name": info["name"] or "?",
            "started_at": info["create_time"],
            "memory_mb": round(mem.rss / _MB, 1) if mem else None,
            "handles": info["num_fds"], "threads": info["num_threads"],
            "cpu_time_s": cpu.user + cpu.system if cpu else None,
            "read_bytes": None, "write_bytes": None,
            "exe": info.get("exe") or None, "args": info.get("cmdline") or None,
        })
    return out


def read_rows(commands: bool = True) -> List[Dict[str, Any]]:
    """Every process, once. Blocking. Raises ``OSError`` when the table itself cannot be read.

    ``commands=False`` leaves out paths and command lines, for a reading that
    only opens a CPU window."""
    if not win_probe.available():
        return _posix_rows(commands)
    rows = [r for r in _windows_counters() if r["pid"] != 0]  # pid 0 is idle time, not a process
    if not commands:
        return rows
    read = [_path_and_command(row["pid"]) for row in rows]
    # A pid can pass to another process between the table and the read. One that has the same
    # start time in a second table held it throughout; asking psutil for each start time instead
    # rescans the whole table for every process it may not open.
    still = {(r["pid"], r["started_at"]) for r in _windows_counters()}
    for row, (exe, args) in zip(rows, read):
        same = (row["pid"], row["started_at"]) in still
        row["exe"], row["args"] = (exe, args) if same else (None, None)
    return rows


def identify(pid: int, started_at: float) -> Tuple[Optional[str], Optional[List[str]]]:
    """``(exe, args)`` of the process that started at ``started_at``, each ``None`` when unreadable
    or when the pid has passed to another process."""
    exe, args = _path_and_command(pid)
    if exe is None and args is None:
        return None, None
    try:
        same = abs(psutil.Process(pid).create_time() - started_at) < _SAME_START_S
    except (psutil.Error, OSError):
        same = False
    return (exe, args) if same else (None, None)


def cwd_of(pid: int) -> Optional[str]:
    """The working directory of ``pid``, or ``None`` when it cannot be read."""
    try:
        return psutil.Process(pid).cwd() or None
    except (psutil.Error, OSError):
        return None
