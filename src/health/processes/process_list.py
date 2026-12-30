"""The process list: every process with its counters and its owner.

Built only when someone asks (``GET /admin/api/machines/processes``), never on a
loop. CPU is a rate, so it needs two readings: the previous build's when it is
recent, else a second one taken after a short wait.

Nothing here returns a path, an argument or a command line: a command line can
carry a secret and the list is readable from another device. ``entry`` names the
module or script an interpreter runs, and nothing else of it.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import Counter
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.concurrency.hot_snapshot import HotSnapshot
from src.concurrency.pools import HEAVY_READ, run_on
from src.diagnostics import ownership
from src.health.ports.port_label import entry_point
from src.health.processes import process_table

logger = logging.getLogger(__name__)

# A CPU window shorter than this is mostly rounding, one longer hides what is busy now.
_MIN_WINDOW_S = 1.0
_MAX_WINDOW_S = 60.0
_MEASURED = ("started_at", "memory_mb", "handles", "threads", "cpu_percent")

Reading = Tuple[float, List[Dict[str, Any]]]


def _key(row: Dict[str, Any]) -> Tuple[int, Any]:
    return row["pid"], row["started_at"]


class ProcessList:
    """Builds the list and keeps the last reading for the next CPU window. Thread-safe."""

    def __init__(self, read_rows: Callable[[bool], List[Dict[str, Any]]] = process_table.read_rows,
                 cwd_of: ownership.CwdOf = process_table.cwd_of,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._read_rows, self._cwd_of = read_rows, cwd_of
        self._clock, self._sleep = clock, sleep
        self._lock = threading.Lock()
        self._previous: Optional[Reading] = None

    def _read(self, commands: bool) -> Reading:
        # Timed at the start: the counters are the first thing a reading takes.
        return self._clock(), self._read_rows(commands)

    def _readings(self) -> Tuple[Reading, Reading]:
        before = self._previous
        if before is None or not _MIN_WINDOW_S <= self._clock() - before[0] <= _MAX_WINDOW_S:
            before = self._read(False)
            self._sleep(_MIN_WINDOW_S)
        now = self._read(True)
        self._previous = now
        return before, now

    def build(self) -> Dict[str, Any]:
        """The payload. Blocking: run it in a worker thread."""
        started = time.perf_counter()
        try:
            with self._lock:
                (before_at, before), (now_at, rows) = self._readings()
        except OSError as exc:
            logger.warning("⚠️ process list: the process table could not be read: %s", exc)
            return {"state": "unknown", "reason": f"the process table could not be read: {type(exc).__name__}",
                    "sampled_at": time.time(), "sample_ms": None, "count": None, "owners": None,
                    "unread": None, "processes": None}
        cpu_before = {_key(r): r["cpu_time_s"] for r in before}
        capacity_s = max(now_at - before_at, 1e-6) * (os.cpu_count() or 1)
        owners = ownership.resolve(
            [{**r, "cmdline": " ".join(r["args"]) if r["args"] else None} for r in rows], self._cwd_of)
        processes = [_view(r, owners[r["pid"]], cpu_before.get(_key(r)), capacity_s) for r in rows]
        return {
            "state": "ok", "reason": None, "sampled_at": time.time(),
            "sample_ms": round((time.perf_counter() - started) * 1000, 1), "count": len(processes),
            "owners": dict(Counter(p["owner"]["class"] for p in processes)),
            "unread": dict(Counter(field for p in processes for field in p["unread"])),
            "processes": processes,
        }


def _view(row: Dict[str, Any], owner: Dict[str, Any], cpu_before: Optional[float], capacity_s: float) -> Dict[str, Any]:
    """One public row. ``unread`` names every field that is ``None`` because it could not be read."""
    cpu = None
    if cpu_before is not None and row["cpu_time_s"] is not None:
        cpu = round(max(0.0, 100.0 * (row["cpu_time_s"] - cpu_before) / capacity_s), 2)
    out = {"pid": row["pid"], "ppid": row["ppid"], "name": row["name"],
           "entry": entry_point(row["name"], row["args"][1:]) if row["args"] else None,
           "started_at": row["started_at"], "memory_mb": row["memory_mb"], "handles": row["handles"],
           "threads": row["threads"], "cpu_percent": cpu, "owner": owner}
    unread = [field for field in _MEASURED if out[field] is None]
    if row["exe"] is None:
        unread.append("path")
    if row["args"] is None:
        unread.append("command_line")
    if owner["class"] == ownership.UNKNOWN:
        unread.append("owner")
    return {**out, "unread": unread}


LIST = ProcessList()


async def _build() -> Dict[str, Any]:
    return await run_on(HEAVY_READ, LIST.build)


SNAPSHOT: "HotSnapshot[Dict[str, Any]]" = HotSnapshot("process list", _build, refresh_after_s=5.0, max_age_s=30.0)
