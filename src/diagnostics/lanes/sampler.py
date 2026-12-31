"""The lane sampler: every few seconds, what each lane uses of this machine.

One read of the kernel's process table per tick gives every process's CPU time,
memory and I/O counters; the difference from the previous tick is summed per
lane, Job or app (``book``, ``markers`` and ``jobs`` say whose each process is).
Read-only: nothing is stopped, signalled or opened for writing.

CPU is always a share of the whole machine: 100% is every logical core busy.
A process that starts and ends between two ticks is never seen, so its CPU is
only in ``unseen``: what the machine used beyond the processes that were read.

Only 64-bit Windows has the one-call table. Reading every process through psutil
costs far too much for this pace, so elsewhere the sampler is ``unsupported``.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from collections import deque
from typing import Any, Callable, Deque, Dict, List, NamedTuple, Optional, Tuple

import psutil

from src.diagnostics import ownership, settings
from src.diagnostics.lanes import history, jobs, markers
from src.diagnostics.lanes.book import Key, Known, ProcessBook
from src.diagnostics.lanes.history import Group, Tick, Usage, cpu_reading
from src.health.core import periodic
from src.health.probes import win_probe
from src.health.processes import process_table
from src.health.processes.process_table import SAME_START_S

logger = logging.getLogger(__name__)

_BOOT_DELAY_S = 15.0
_FLUSH_S = 60.0
# Ticks held while the database refuses writes: an hour at the default interval.
_MAX_PENDING = 720
# A longer gap is a sleeping machine or a stalled hub, and its usage belongs to no one minute.
_MAX_WINDOW_S = 60.0
_COST_TICKS = 120
_MB = 1024 ** 2


class _Counters(NamedTuple):
    cpu_s: float
    read_bytes: int
    write_bytes: int


def _busy_s() -> float:
    """CPU seconds this machine has spent on anything but idling, all cores together."""
    times = psutil.cpu_times()
    return times.user + times.system


def supported() -> bool:
    return win_probe.available()


class LaneSampler:
    """One worker thread ticks; request handlers read :meth:`current`."""

    def __init__(self, *, read_rows: Callable[[bool], List[Dict[str, Any]]] = process_table.read_rows,
                 book: Optional[ProcessBook] = None, read_markers: Optional[Callable[[], markers.Markers]] = None,
                 read_jobs: Optional[Callable[[], jobs.RunningJobs]] = None,
                 write: Callable[[List[Tick], float], None] = history.write, busy_s: Callable[[], float] = _busy_s,
                 cores: Optional[int] = None, wall: Callable[[], float] = time.time,
                 steady: Callable[[], float] = time.monotonic) -> None:
        self._read_rows, self._write, self._busy = read_rows, write, busy_s
        self._book = book or ProcessBook(process_table.identify, process_table.cwd_of)
        self._markers = read_markers or markers.MarkerReader().read
        self._jobs = read_jobs or jobs.JobsReader().read
        self._cores = cores or os.cpu_count() or 1
        self._wall, self._steady = wall, steady
        self._before: Dict[Key, _Counters] = {}
        self._before_at: Optional[Tuple[float, float, float]] = None  # steady, wall, busy CPU seconds
        self._gate_lane: Dict[Key, Tuple[str, int]] = {}
        self._pending: Deque[Tick] = deque(maxlen=_MAX_PENDING)
        self._flushed_at: Optional[float] = None
        self._lock = threading.Lock()
        self._latest: Optional[Tick] = None
        self._interval_s = settings.DiagnosticsSettings().lane_interval_s
        self._store_state = "ok"
        self._cost: Deque[Tuple[float, float]] = deque(maxlen=_COST_TICKS)

    # ---------------------------------------------------------------- one tick

    def tick(self, cfg: Dict[str, Any]) -> None:
        """Read once, attribute, and store what is due. Blocking: run it in a worker thread."""
        cpu_started = time.thread_time()
        tick = self._sample()
        if tick is not None:
            self._pending.append(tick)
            self._flush(tick.ts, float(cfg["history_days"]))
        with self._lock:
            self._latest = tick or self._latest
            self._interval_s = float(cfg["interval_s"])
            if tick is not None:
                self._cost.append((time.thread_time() - cpu_started, tick.window_s))

    def _sample(self) -> Optional[Tick]:
        now, wall, busy = self._steady(), self._wall(), self._busy()
        rows = [r for r in self._read_rows(False) if r["started_at"] is not None]
        self._book.update(rows, now)
        after = {(r["pid"], r["started_at"]): _Counters(r["cpu_time_s"], r["read_bytes"], r["write_bytes"]) for r in rows}
        before, before_at = self._before, self._before_at
        self._before, self._before_at = after, (now, wall, busy)
        if before_at is None or not 0 < now - before_at[0] <= _MAX_WINDOW_S:
            return None
        window = now - before_at[0]
        running = self._jobs()
        usage = self._sum(rows, before, after, before_at[1], running)
        capacity = window * self._cores
        # Both clocks are read a moment before the table, so a full machine can read slightly over.
        total = sum(u.cpu_s for group, u in usage.items() if not group.stage)
        if total > capacity:
            usage = {g: u._replace(cpu_s=u.cpu_s * capacity / total) for g, u in usage.items()}
        return Tick(ts=wall, window_s=window, cores=self._cores,
                    busy_s=min(capacity, max(0.0, busy - before_at[2])), usage=usage, jobs=running)

    def _sum(self, rows: List[Dict[str, Any]], before: Dict[Key, _Counters], after: Dict[Key, _Counters],
             before_wall: float, running: jobs.RunningJobs) -> Dict[Group, Usage]:
        marks = self._markers()
        self._gate_lane = {k: v for k, v in self._gate_lane.items() if k in after}
        gates = {key: gate for key in after if (gate := marks.gates.get(key[0])) and markers.names(gate.since, key[1])}
        for key, gate in gates.items():
            session = self._book.known[key].session
            if session is not None and gate.repo and gate.issue is not None:
                self._gate_lane[session] = (gate.repo, gate.issue)
        out: Dict[Group, Usage] = {}
        for row in rows:
            key = (row["pid"], row["started_at"])
            now, then = after[key], before.get(key)
            if then is None:
                # Started since the last tick: all it has used is this window's. Older: no window yet.
                then = _Counters(0.0, 0, 0) if key[1] >= before_wall else now
            known = self._book.known[key]
            used = Usage(max(0.0, now.cpu_s - then.cpu_s), row["memory_mb"],
                         max(0, now.read_bytes - then.read_bytes), max(0, now.write_bytes - then.write_bytes), 1)
            group = self._group(known, marks, running)
            out[group] = out[group].plus(used) if group in out else used
            gate = next((gates[k] for k in known.chain if k in gates), None) if gates else None
            if gate is not None and group.kind == history.LANE:
                stage = group._replace(stage=gate.stage)
                out[stage] = out[stage].plus(used) if stage in out else used
        return out

    def _group(self, known: Known, marks: markers.Markers, running: jobs.RunningJobs) -> Group:
        owner = known.owner
        for pid, started in known.chain:  # a Job's agent session is the Job's, not a lane
            root = running.roots.get(pid)
            if root is not None and abs(root[0] - started) <= SAME_START_S:
                return history.job_group(root[1])
        if known.by_executor and not running.complete:
            return Group(history.UNKNOWN, history.UNKNOWN, None, None, "")
        if known.session is not None:
            repo, issue = self._lane_of(known, marks)
            pid, started = known.session
            key = f"{repo}#{issue}" if issue is not None else f"{repo or 'session'}@{pid}-{int(started)}"
            return Group(history.LANE, key, repo, issue, "")
        if owner["issue"] is not None:  # it runs from an issue's worktree, whoever started it
            return Group(history.LANE, f"{owner['repo']}#{owner['issue']}", owner["repo"], owner["issue"], "")
        app = owner["repo"] or owner["app"]
        if app:
            return Group(history.APP, app, owner["repo"], None, "")
        kind = history.OTHER if owner["class"] == ownership.NON_FLEET else history.UNKNOWN
        return Group(kind, kind, None, None, "")

    def _lane_of(self, known: Known, marks: markers.Markers) -> Tuple[Optional[str], Optional[int]]:
        """The session's repo and issue: its claim, else a gate it ran in a worktree, else where it started.

        One answer for the whole session, so a tool that merely names another checkout does not split the lane."""
        for pid, started in known.chain:
            claim = marks.claims.get(pid)
            if claim is not None and markers.names(claim.since, started):
                return claim.repo, claim.issue
        if known.session in self._gate_lane:
            return self._gate_lane[known.session]
        root = self._book.known.get(known.session)
        lane = (root.owner if root else known.owner)["lane"]
        return lane["repo"], lane["issue"]

    def _flush(self, now: float, keep_days: float) -> None:
        if self._flushed_at is None:
            self._flushed_at = now
        if now - self._flushed_at < _FLUSH_S:
            return
        self._flushed_at = now
        try:
            self._write(list(self._pending), keep_days)
        except (sqlite3.Error, OSError) as exc:
            logger.warning("⚠️ lane sampler: %d samples not saved yet: %s", len(self._pending), exc)
            store_state = "failed"  # state-literal-exempt: the last write's outcome, recomputed at every write, never a lifecycle
        else:
            self._pending.clear()
            store_state = "ok"
        with self._lock:
            self._store_state = store_state

    # ------------------------------------------------------------------ reads

    def current(self) -> Dict[str, Any]:
        """The last tick's lanes and everything else, busiest first, from memory."""
        with self._lock:
            tick, interval, store_state, cost = self._latest, self._interval_s, self._store_state, list(self._cost)
        base = {"interval_s": interval, "store": store_state, "cores": self._cores, "sampler": self._cost_view(cost)}
        empty = {"sampled_at": None, "machine": None, "unseen": None, "owners": None, "jobs": None,
                 "lanes": None, "others": None}
        if not supported():
            return {**base, **empty, "state": "unsupported", "reason": "lanes are sampled on 64-bit Windows only"}
        if tick is None:
            return {**base, **empty, "state": "unknown", "reason": "no sample yet"}
        if self._wall() - tick.ts > max(4 * interval, 30.0):
            return {**base, **empty, "state": "unknown", "reason": "the last sample is stale", "sampled_at": tick.ts}
        stages: Dict[str, List[Dict[str, Any]]] = {}
        for group, usage in tick.usage.items():
            if group.stage:
                stages.setdefault(group.key, []).append({"stage": group.stage, **_now_view(usage, tick)})
        whole = sorted(((g, u) for g, u in tick.usage.items() if not g.stage), key=lambda gu: -gu[1].cpu_s)
        rows = [{**g.view(), **_now_view(u, tick)} for g, u in whole]
        return {**base, "state": "ok", "reason": None, "sampled_at": tick.ts,
                "machine": cpu_reading(tick.busy_s, tick.window_s, tick.cores),
                "unseen": cpu_reading(tick.busy_s - sum(u.cpu_s for _, u in whole), tick.window_s, tick.cores),
                "owners": _owners(tick), "jobs": tick.jobs.view(),
                "lanes": [{**r, "stages": stages.get(r["key"], [])} for r in rows if r["kind"] == history.LANE],
                "others": [r for r in rows if r["kind"] != history.LANE]}

    def _cost_view(self, cost: List[Tuple[float, float]]) -> Dict[str, Any]:
        """What the sampler itself uses, over its last ticks, as a share of the machine and of one core."""
        seconds = sum(window for _, window in cost)
        if not seconds:
            return {"cpu_percent": None, "one_core_percent": None, "samples": 0}
        used = 100.0 * sum(cpu for cpu, _ in cost) / seconds
        return {"cpu_percent": round(used / self._cores, 3), "one_core_percent": round(used, 2), "samples": len(cost)}


def _owners(tick: Tick) -> Dict[str, Dict[str, Any]]:
    """The whole machine split by owner type: together the entries are every core for the whole window."""
    spent = dict.fromkeys((history.LANE, history.JOB, history.APP, history.OTHER, history.UNKNOWN), 0.0)
    for group, usage in tick.usage.items():
        if not group.stage:
            spent[group.kind] += usage.cpu_s
    seen = sum(spent.values())
    spent["unseen"] = max(0.0, tick.busy_s - seen)
    spent["idle"] = tick.window_s * tick.cores - max(tick.busy_s, seen)
    return {owner: cpu_reading(cpu_s, tick.window_s, tick.cores) for owner, cpu_s in spent.items()}


def _now_view(usage: Usage, tick: Tick) -> Dict[str, Any]:
    return {**cpu_reading(usage.cpu_s, tick.window_s, tick.cores), "memory_mb": round(usage.memory_mb),
            "read_mb_s": round(usage.read_bytes / _MB / tick.window_s, 2),
            "write_mb_s": round(usage.write_bytes / _MB / tick.window_s, 2), "processes": usage.processes}


SAMPLER = LaneSampler()


def _load_cfg() -> Dict[str, Any]:
    cfg = settings.load_settings()
    return {"interval_s": cfg.lane_interval_s, "history_days": cfg.lane_history_days}


async def run_loop() -> None:
    """Sample for the hub's lifetime; returns at once where the process table has no one-call read."""
    await periodic.run_periodic(
        "lane sampler", load_cfg=_load_cfg, tick=SAMPLER.tick, interval_of=lambda cfg: cfg["interval_s"],
        floor_s=1.0, enabled_of=lambda _cfg: supported(), boot_delay_of=lambda _cfg: _BOOT_DELAY_S,
        disabled_in="this platform (64-bit Windows only)")
