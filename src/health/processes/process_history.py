"""Every process's CPU time and memory over the last hours, for the process flags.

Fed by the health watch's own tick (``watch.sample_once``), so it adds no loop.
Unlike the watch's history it keeps every process, not the largest ones: a stuck
process is near the top of nothing. In memory only, so a hub restart starts it
again and the flags that need a window say so until it has filled.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import (
    Any,
    Callable,
    Deque,
    Dict,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Tuple,
)

from src.health.probes import win_context
from src.health.processes import process_table

logger = logging.getLogger(__name__)

Key = Tuple[int, float]  # pid and start time: Windows reuses pids


class Reading(NamedTuple):
    ts: float
    cpu_time_s: Optional[float]
    memory_mb: Optional[float]
    responding: Optional[bool]  # None: it shows no window, or the windows could not be read


@dataclass(frozen=True)
class View:
    """The history as of one moment. ``since`` is when it started without a gap."""

    since: Optional[float]
    latest: Optional[float]
    readings: Mapping[Key, List[Reading]]


def _responding() -> Dict[int, bool]:
    if not win_context.available():
        return {}
    try:
        return win_context.windows_responding()
    except OSError as exc:
        logger.info("ℹ️ process history: the windows could not be read: %s", exc)
        return {}


def window_s(cfg: Dict[str, Any]) -> float:
    """How far back the flags look: the longest window any of them needs."""
    flags = cfg["flags"]
    return max(float(cfg["leak"]["window_hours"]) * 3600, float(flags["stuck"]["flat_minutes"]) * 60,
               float(flags["stuck"]["not_responding_minutes"]) * 60, float(flags["runaway"]["cpu_minutes"]) * 60)


class ProcessHistory:
    """Thread-safe: the health watch's worker thread writes, requests read."""

    def __init__(self, read_rows: Callable[[bool], List[Dict[str, Any]]] = process_table.read_rows,
                 responding: Callable[[], Dict[int, bool]] = _responding,
                 clock: Callable[[], float] = time.time) -> None:
        self._read_rows, self._responding, self._clock = read_rows, responding, clock
        self._lock = threading.Lock()
        self._since: Optional[float] = None
        self._latest: Optional[float] = None
        self._readings: Dict[Key, Deque[Reading]] = {}

    def record(self, cfg: Dict[str, Any]) -> None:
        """Add one reading of every process and drop those that have exited. Blocking.

        A table that cannot be read leaves the history as it was, and it then
        goes stale instead of reading as "nothing moved"."""
        now = self._clock()
        try:
            rows = self._read_rows(False)
        except OSError as exc:
            logger.warning("⚠️ process history: the process table could not be read: %s", exc)
            return
        windows = self._responding()
        # One interval more than the window, so a full window is always held.
        cutoff = now - window_s(cfg) - 2 * float(cfg["interval_s"])
        gap = float(cfg["interval_s"]) * float(cfg["stale_after_intervals"])
        with self._lock:
            if self._latest is None or now - self._latest > gap:
                self._since, self._readings = now, {}
            kept: Dict[Key, Deque[Reading]] = {}
            for row in rows:
                if row["started_at"] is None:
                    continue
                key = (row["pid"], row["started_at"])
                series = self._readings.get(key) or deque()
                series.append(Reading(now, row["cpu_time_s"], row["memory_mb"], windows.get(row["pid"])))
                while series[0].ts < cutoff:
                    series.popleft()
                kept[key] = series
            self._readings, self._latest = kept, now

    def view(self) -> View:
        with self._lock:
            return View(self._since, self._latest, {key: list(series) for key, series in self._readings.items()})


HISTORY = ProcessHistory()
