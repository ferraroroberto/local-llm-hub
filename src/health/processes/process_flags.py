"""Which processes are stuck, runaway or orphaned, each with its reason and readings.

Detection only: nothing here stops, restarts or signals a process. ``evaluate`` is
a pure function of the process list, the history, the context reads and the
config, so every flag and near miss is tested with plain rows.

Each check reports its own state, because a check that could not be made must
not read as "nothing found": ``ok``, ``unknown`` (with the reason) or
``unsupported`` (this platform cannot answer it).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import (
    Any,
    Callable,
    Collection,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
)

import psutil

from src.concurrency.pools import HEAVY_READ, run_on
from src.diagnostics import ownership
from src.health import settings
from src.health.classifier import growth_per_hour
from src.health.probes import win_context
from src.health.processes import process_history, process_list
from src.health.processes.process_history import Reading, View

logger = logging.getLogger(__name__)

NOT_RESPONDING, NO_PROGRESS = "not_responding", "no_progress"
RUNAWAY_CPU, RUNAWAY_MEMORY, ORPHANED = "runaway_cpu", "runaway_memory", "orphaned"
CHECKS = {NOT_RESPONDING: "stuck", NO_PROGRESS: "stuck", RUNAWAY_CPU: "runaway", RUNAWAY_MEMORY: "runaway",
          ORPHANED: "orphaned"}

Flag = Dict[str, Any]


@dataclass(frozen=True)
class Context:
    """The reads that tell waiting from stuck; one that could not be taken is ``None``."""

    windows: bool  # whether this is Windows, the only platform that answers all of them
    services: Optional[Collection[int]] = None
    responding: Optional[Mapping[int, bool]] = None
    listening: Optional[Collection[int]] = None


def _listening_pids() -> Set[int]:
    """Every process that has a TCP listener or a bound UDP port: it may be waiting for a client."""
    return {c.pid for c in psutil.net_connections("inet")
            if c.pid and (c.status == psutil.CONN_LISTEN or not c.raddr)}


def _try(what: str, read: Callable[[], Any]) -> Any:
    try:
        return read()
    except (OSError, psutil.Error) as exc:
        logger.info("ℹ️ process flags: the %s could not be read: %s", what, exc)
        return None


def read_context() -> Context:
    """This machine's services, windows and listeners. Blocking."""
    if not win_context.available():
        return Context(windows=False)
    return Context(True, _try("services", win_context.service_pids),
                   _try("windows", win_context.windows_responding), _try("listening ports", _listening_pids))


def _trailing(readings: Sequence[Reading], span_s: float) -> List[Reading]:
    """The newest readings that cover at least ``span_s``, or ``[]`` when they do not reach that far."""
    for i in range(len(readings) - 1, -1, -1):
        if readings[-1].ts - readings[i].ts >= span_s:
            return list(readings[i:])
    return []


def _flag(check: str, reason: str, readings: Dict[str, Any]) -> Flag:
    return {"kind": CHECKS[check], "check": check, "reason": reason, "readings": readings}


def _minutes(seconds: float) -> int:
    return round(seconds / 60)


def _not_responding(pid: int, series: Sequence[Reading], ctx: Context, limits: Dict[str, Any],
                    now: float) -> Optional[Flag]:
    if ctx.responding is None or ctx.responding.get(pid) is not False:
        return None
    since = now
    for reading in reversed(series):
        if reading.responding is not False:
            break
        since = reading.ts
    if now - since < float(limits["not_responding_minutes"]) * 60:
        return None
    minutes = _minutes(now - since)
    return _flag(NOT_RESPONDING, f"Its window has not responded at any reading for {minutes} min", {"minutes": minutes})


def _no_progress(row: Dict[str, Any], series: Sequence[Reading], ctx: Context, limits: Dict[str, Any],
                 parents: Collection[int]) -> Optional[Flag]:
    """No CPU used while holding resources, with nothing the process could be waiting for."""
    pid, memory, handles = row["pid"], row["memory_mb"], row["handles"]
    holding = ((memory is not None and memory >= float(limits["holding_memory_mb"]))
               or (handles is not None and handles >= float(limits["holding_handles"])))
    waiting = (pid in ctx.services or pid in ctx.listening or pid in ctx.responding or pid in parents
               or ownership.is_os_process(row["name"]))
    if not holding or waiting:
        return None
    window = _trailing(series, float(limits["flat_minutes"]) * 60)
    if not window or window[0].cpu_time_s is None or window[-1].cpu_time_s is None:
        return None
    used = window[-1].cpu_time_s - window[0].cpu_time_s
    if used > float(limits["flat_cpu_s"]):
        return None
    minutes = _minutes(window[-1].ts - window[0].ts)
    held = " and ".join(part for part in (f"{memory:,.0f} MB" if memory is not None else "",
                                          f"{handles:,} handles" if handles is not None else "") if part)
    return _flag(NO_PROGRESS, f"Used {used:.2f} s of CPU in {minutes} min while holding {held}; it has no window, "
                              "listening port, child process or service to be waiting for",
                 {"minutes": minutes, "cpu_s": round(used, 2), "memory_mb": memory, "handles": handles})


def _runaway_cpu(series: Sequence[Reading], limits: Dict[str, Any]) -> Optional[Flag]:
    window = _trailing(series, float(limits["cpu_minutes"]) * 60)
    if not window or any(r.cpu_time_s is None for r in window):
        return None
    # A share of one core: a single spinning thread is 4 % of a 24-core machine and would never stand out.
    steps = [100.0 * (b.cpu_time_s - a.cpu_time_s) / max(b.ts - a.ts, 1e-6) for a, b in zip(window, window[1:])]
    if not steps or min(steps) < float(limits["cpu_core_percent"]):
        return None
    span = window[-1].ts - window[0].ts
    average = 100.0 * (window[-1].cpu_time_s - window[0].cpu_time_s) / span
    return _flag(RUNAWAY_CPU, f"Used {average:.0f}% of a core for {_minutes(span)} min without a pause",
                 {"minutes": _minutes(span), "core_percent": round(average, 1), "lowest_core_percent": round(min(steps), 1)})


def _runaway_memory(series: Sequence[Reading], cfg: Dict[str, Any]) -> Optional[Flag]:
    """The leak rule's own memory limits, applied to every process instead of the largest ones."""
    rule = cfg["process"]["memory_mb"]
    limit = rule.get("watch_rate_per_hour")
    if not series or limit is None:
        return None
    cutoff = series[-1].ts - float(cfg["leak"]["window_hours"]) * 3600
    points = [(r.ts, r.memory_mb) for r in series if r.memory_mb is not None and r.ts >= cutoff]
    if not points or points[-1][1] < float(rule.get("rate_min_value") or 0):
        return None
    rate = growth_per_hour(points, cfg["leak"])
    if rate is None or rate < float(limit):
        return None
    minutes = _minutes(points[-1][0] - points[0][0])
    return _flag(RUNAWAY_MEMORY, f"Memory grew {rate:,.0f} MB an hour over {minutes} min, to {points[-1][1]:,.0f} MB",
                 {"minutes": minutes, "memory_mb": points[-1][1], "mb_per_hour": round(rate, 1)})


def _orphaned(row: Dict[str, Any], ctx: Context, limits: Dict[str, Any], now: float) -> Optional[Flag]:
    pid = row["pid"]
    if row["owner"]["parent"] != "gone" or row["started_at"] is None:
        return None
    # An app with a window that answers was opened by a launcher that exited; someone is using it.
    if pid in ctx.services or ownership.is_os_process(row["name"]) or ctx.responding.get(pid):
        return None
    age = now - row["started_at"]
    if age < float(limits["min_age_minutes"]) * 60:
        return None
    return _flag(ORPHANED, f"The process that started it is gone, it is not a service, and it is {_minutes(age)} min old",
                 {"parent": "gone", "ppid": row["ppid"], "service": False, "age_minutes": _minutes(age)})


def _window_check(view: View, need_s: float, cfg: Dict[str, Any], now: float) -> Dict[str, Any]:
    """Whether the history reaches back ``need_s`` and is recent."""
    if view.latest is None or view.since is None:
        return {"state": "unknown", "reason": "no process reading yet"}
    if now - view.latest > float(cfg["interval_s"]) * float(cfg["stale_after_intervals"]):
        return {"state": "unknown", "reason": f"the last process reading is {_minutes(now - view.latest)} min old"}
    if view.latest - view.since < need_s:
        return {"state": "unknown", "reason": f"watched for {_minutes(view.latest - view.since)} of the "
                                              f"{_minutes(need_s)} min it needs"}
    return {"state": "ok", "reason": None}


def _checks(view: View, ctx: Context, cfg: Dict[str, Any], now: float) -> Dict[str, Dict[str, Any]]:
    flags, leak = cfg["flags"], cfg["leak"]
    # The growth rule needs both a span and a number of samples; the samples are one interval apart.
    growth_s = max(float(leak["min_span_hours"]) * 3600, (int(leak["min_samples"]) - 1) * float(cfg["interval_s"]))
    needs = {NOT_RESPONDING: float(flags["stuck"]["not_responding_minutes"]) * 60,
             NO_PROGRESS: float(flags["stuck"]["flat_minutes"]) * 60,
             RUNAWAY_CPU: float(flags["runaway"]["cpu_minutes"]) * 60, RUNAWAY_MEMORY: growth_s}
    checks = {name: _window_check(view, need, cfg, now) for name, need in needs.items()}
    checks[ORPHANED] = {"state": "ok", "reason": None}
    reads = {"services": ctx.services, "windows": ctx.responding, "listening ports": ctx.listening}
    wanted = {NOT_RESPONDING: ("windows",), NO_PROGRESS: tuple(reads), ORPHANED: ("services", "windows")}
    for name, names in wanted.items():
        missing = [n for n in names if reads[n] is None]
        if not ctx.windows:
            checks[name] = {"state": "unsupported", "reason": "read on Windows only"}
        elif missing:
            checks[name] = {"state": "unknown", "reason": f"the {' and '.join(missing)} could not be read"}
    return checks


def _not_judged(rows: Sequence[Dict[str, Any]], view: View) -> Dict[str, int]:
    """How many processes each check had to pass over because a reading it rests on was refused."""
    last = [series[-1] for series in view.readings.values() if series]
    return {NOT_RESPONDING: 0, NO_PROGRESS: sum(r.cpu_time_s is None for r in last),
            RUNAWAY_CPU: sum(r.cpu_time_s is None for r in last), RUNAWAY_MEMORY: sum(r.memory_mb is None for r in last),
            ORPHANED: sum(r["owner"]["parent"] == "unknown" for r in rows)}


def evaluate(listing: Dict[str, Any], view: View, ctx: Context, cfg: Dict[str, Any], now: float) -> Dict[str, Any]:
    """The flagged processes and the state of each check, from one ``ProcessList`` answer."""
    if listing["processes"] is None:
        blind = {"state": "unknown", "reason": listing["reason"], "not_judged": None}
        return {"state": "unknown", "reason": listing["reason"], "checks": {name: dict(blind) for name in CHECKS},
                "flagged": None}
    limits, checks = cfg["flags"], _checks(view, ctx, cfg, now)
    rows = listing["processes"]
    parents = {r["ppid"] for r in rows if r["owner"]["parent"] == "running"}
    ignored = {name.lower() for name in cfg["ignore_processes"]}
    made = {name for name, check in checks.items() if check["state"] == "ok"}
    flagged = []
    for row in rows:
        if str(row["name"]).lower() in ignored:
            continue
        series = view.readings.get((row["pid"], row["started_at"]), [])
        found = [
            _not_responding(row["pid"], series, ctx, limits["stuck"], now) if NOT_RESPONDING in made else None,
            _no_progress(row, series, ctx, limits["stuck"], parents) if NO_PROGRESS in made else None,
            _runaway_cpu(series, limits["runaway"]) if RUNAWAY_CPU in made else None,
            _runaway_memory(series, cfg) if RUNAWAY_MEMORY in made else None,
            _orphaned(row, ctx, limits["orphaned"], now) if ORPHANED in made else None,
        ]
        flags = [flag for flag in found if flag]
        if flags:
            flagged.append({**{k: row[k] for k in ("pid", "started_at", "name", "entry", "memory_mb", "owner")},
                            "report_only": row["owner"]["class"] == ownership.FLEET, "flags": flags})
    skipped = _not_judged(rows, view)
    checks = {name: {**check, "not_judged": skipped[name] if name in made else None} for name, check in checks.items()}
    blind_checks = [name for name, check in checks.items() if check["state"] == "unknown"]
    return {"state": "unknown" if blind_checks else "ok",
            "reason": f"not confirmed: {', '.join(blind_checks)}" if blind_checks else None,
            "checks": checks, "flagged": flagged}


async def current() -> Dict[str, Any]:
    """The flags for this machine now, from the shared process list and the history."""
    listing, age_s = await process_list.SNAPSHOT.get()

    def judge() -> Dict[str, Any]:
        return evaluate(listing, process_history.HISTORY.view(), read_context(), settings.load(), time.time())

    return {**await run_on(HEAVY_READ, judge), "sampled_at": listing["sampled_at"], "age_s": round(age_s, 1)}
