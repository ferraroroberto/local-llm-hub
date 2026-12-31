"""The lane history: every sample for a day, one-minute sums for the retention window.

Kept in the diagnostics database (``store``). A lane has one whole-lane row per
sample (``stage`` empty) and, while a gate runs in it, one more for the part of
it inside that gate, under the gate's stage. The stage rows are a breakdown of
the whole, so totals read one kind or the other and never add the two.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from src.diagnostics import store
from src.diagnostics.lanes.jobs import RunningJobs

logger = logging.getLogger(__name__)

LANE, JOB, APP, OTHER, UNKNOWN = "lane", "job", "app", "other", "unknown"
_JOB_KEY = "job:"  # a timeline is asked by key alone, and a Job may share its name with an app
RAW_KEEP_S = 86400.0
_MB = 1024 ** 2
# Raw rows for longer than this are too many for one answer; the minutes serve it.
MAX_RAW_HOURS = 6.0


def cpu_reading(cpu_s: float, seconds: float, cores: int) -> Dict[str, Any]:
    """CPU seconds as a share of the whole machine, never over 100, with the cores that is."""
    used = min(float(cores), max(0.0, cpu_s) / seconds) if seconds > 0 else 0.0
    return {"cpu_percent": round(100.0 * used / cores, 1), "cores_used": round(used, 1), "cores": cores}


class Group(NamedTuple):
    """Whose usage a row is. ``kind`` is one of the five above."""

    kind: str
    key: str
    repo: Optional[str]
    issue: Optional[int]
    stage: str

    def view(self) -> Dict[str, Any]:
        return {"kind": self.kind, "key": self.key, "repo": self.repo, "issue": self.issue,
                "job_id": self.key.removeprefix(_JOB_KEY) if self.kind == JOB else None}


def job_group(job_id: str) -> Group:
    return Group(JOB, _JOB_KEY + job_id, None, None, "")


class Usage(NamedTuple):
    cpu_s: float
    memory_mb: float
    read_bytes: int
    write_bytes: int
    processes: int

    def plus(self, other: "Usage") -> "Usage":
        return Usage(*(a + b for a, b in zip(self, other)))


class Tick(NamedTuple):
    ts: float
    window_s: float
    cores: int
    busy_s: float
    usage: Dict[Group, Usage]
    jobs: RunningJobs = RunningJobs()


def write(ticks: List[Tick], keep_days: float) -> None:
    """Store ``ticks``, add them to their minutes and drop what is past its keep, in one transaction."""
    with store.connect() as conn:
        groups = {group for tick in ticks for group in tick.usage}
        conn.executemany("INSERT OR IGNORE INTO lane_groups (kind, key, repo, issue, stage) VALUES (?, ?, ?, ?, ?)", groups)
        ids = {group: conn.execute("SELECT id FROM lane_groups WHERE kind = ? AND key = ? AND stage = ?",
                                   (group.kind, group.key, group.stage)).fetchone()[0] for group in groups}
        raw: List[Tuple[Any, ...]] = []
        minutes: List[Tuple[Any, ...]] = []
        for tick in ticks:
            minute = int(tick.ts // 60) * 60
            for group, use in tick.usage.items():
                raw.append((ids[group], tick.ts, tick.window_s, *use))
                minutes.append((ids[group], minute, tick.window_s, use.cpu_s, use.cpu_s / tick.window_s, use.memory_mb,
                                use.memory_mb, use.read_bytes, use.write_bytes, use.processes))
        conn.executemany("INSERT OR REPLACE INTO lane_samples (group_id, ts, seconds, cpu_s, memory_mb, read_bytes,"
                         " write_bytes, processes) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", raw)
        conn.executemany(
            "INSERT INTO lane_minutes (group_id, ts, samples, seconds, cpu_s, cores_peak, memory_mb_sum, memory_mb_peak,"
            " read_bytes, write_bytes, processes_peak) VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(group_id, ts) DO UPDATE SET samples = samples + 1, seconds = seconds + excluded.seconds,"
            " cpu_s = cpu_s + excluded.cpu_s, cores_peak = MAX(cores_peak, excluded.cores_peak),"
            " memory_mb_sum = memory_mb_sum + excluded.memory_mb_sum,"
            " memory_mb_peak = MAX(memory_mb_peak, excluded.memory_mb_peak),"
            " read_bytes = read_bytes + excluded.read_bytes, write_bytes = write_bytes + excluded.write_bytes,"
            " processes_peak = MAX(processes_peak, excluded.processes_peak)", minutes)
        conn.executemany(
            "INSERT INTO lane_machine_minutes (ts, seconds, cores, busy_s) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(ts) DO UPDATE SET seconds = seconds + excluded.seconds, cores = excluded.cores,"
            " busy_s = busy_s + excluded.busy_s",
            [(int(t.ts // 60) * 60, t.window_s, t.cores, t.busy_s) for t in ticks])
        _prune(conn, ticks[-1].ts if ticks else time.time(), keep_days)


def _prune(conn: Any, now: float, keep_days: float) -> None:
    # Named by group so both deletes walk the primary key instead of the whole table.
    conn.execute("DELETE FROM lane_samples WHERE group_id IN (SELECT id FROM lane_groups) AND ts < ?", (now - RAW_KEEP_S,))
    conn.execute("DELETE FROM lane_minutes WHERE group_id IN (SELECT id FROM lane_groups) AND ts < ?",
                 (now - keep_days * 86400.0,))
    conn.execute("DELETE FROM lane_machine_minutes WHERE ts < ?", (now - keep_days * 86400.0,))
    conn.execute("DELETE FROM lane_groups WHERE NOT EXISTS (SELECT 1 FROM lane_minutes m WHERE m.group_id = lane_groups.id)"
                 " AND NOT EXISTS (SELECT 1 FROM lane_samples s WHERE s.group_id = lane_groups.id)")


def _totals_view(row: Any, cores: int) -> Dict[str, Any]:
    """One group's sums. CPU is averaged over the time it was running, not over the whole window."""
    return {**cpu_reading(row["cpu_s"], row["seconds"], cores),
            "peak_cpu_percent": cpu_reading(row["cores_peak"], 1.0, cores)["cpu_percent"],
            "cpu_seconds": round(row["cpu_s"], 1), "active_s": round(row["seconds"]),
            "memory_mb": round(row["memory_mb_sum"] / row["samples"]), "peak_memory_mb": round(row["memory_mb_peak"]),
            "read_mb": round(row["read_bytes"] / _MB, 1), "write_mb": round(row["write_bytes"] / _MB, 1),
            "peak_processes": row["processes_peak"]}


def totals(hours: float) -> Dict[str, Any]:
    """Per lane, gate stage, Job and app over the last ``hours``, busiest first. Blocking."""
    now = time.time()
    since = now - hours * 3600.0
    with store.connect() as conn:
        machine = conn.execute("SELECT MIN(ts) AS first, MAX(ts) AS last, SUM(seconds) AS seconds, MAX(cores) AS cores,"
                               " SUM(busy_s) AS busy_s FROM lane_machine_minutes WHERE ts >= ?", (since,)).fetchone()
        rows = conn.execute(
            "SELECT g.kind, g.key, g.repo, g.issue, g.stage, SUM(m.samples) AS samples, SUM(m.seconds) AS seconds,"
            " SUM(m.cpu_s) AS cpu_s, MAX(m.cores_peak) AS cores_peak, SUM(m.memory_mb_sum) AS memory_mb_sum,"
            " MAX(m.memory_mb_peak) AS memory_mb_peak, SUM(m.read_bytes) AS read_bytes,"
            " SUM(m.write_bytes) AS write_bytes, MAX(m.processes_peak) AS processes_peak, MAX(m.ts) AS last_seen"
            " FROM lane_groups g JOIN lane_minutes m ON m.group_id = g.id AND m.ts >= ? GROUP BY g.id"
            " ORDER BY cpu_s DESC", (since,)).fetchall()
    if machine["seconds"] is None:
        return {"state": "unknown", "reason": "no history in this window yet", "hours": hours, "since": None,
                "until": None, "measured_s": 0, "machine": None, "lanes": [], "others": []}
    cores = machine["cores"]
    stages: Dict[str, List[Dict[str, Any]]] = {}
    lanes: List[Dict[str, Any]] = []
    others: List[Dict[str, Any]] = []
    for row in rows:
        view = _totals_view(row, cores)
        if row["stage"]:
            stages.setdefault(row["key"], []).append({"stage": row["stage"], **view})
            continue
        group = Group(row["kind"], row["key"], row["repo"], row["issue"], "")
        (lanes if row["kind"] == LANE else others).append({**group.view(), "last_seen": row["last_seen"], **view})
    return {"state": "ok", "reason": None, "hours": hours, "since": machine["first"], "until": machine["last"] + 60,
            "measured_s": round(machine["seconds"]), "machine": cpu_reading(machine["busy_s"], machine["seconds"], cores),
            "lanes": [{**lane, "stages": stages.get(lane["key"], [])} for lane in lanes], "others": others}


def series(key: str, hours: float, *, stage: str = "", raw: bool = False) -> List[Dict[str, Any]]:
    """One lane's, Job's or app's history, oldest first: a point per minute, or per sample with ``raw``. Blocking."""
    since = time.time() - hours * 3600.0
    with store.connect() as conn:
        cores = conn.execute("SELECT MAX(cores) FROM lane_machine_minutes").fetchone()[0]
        if raw:
            rows = conn.execute(
                "SELECT s.ts, s.seconds, s.cpu_s, s.memory_mb, s.read_bytes, s.write_bytes, s.processes"
                " FROM lane_groups g JOIN lane_samples s ON s.group_id = g.id AND s.ts >= ?"
                " WHERE g.key = ? AND g.stage = ? ORDER BY s.ts", (since, key, stage)).fetchall()
        else:
            rows = conn.execute(
                "SELECT m.ts, m.seconds, m.cpu_s, m.memory_mb_sum / m.samples AS memory_mb, m.read_bytes, m.write_bytes,"
                " m.processes_peak AS processes FROM lane_groups g JOIN lane_minutes m ON m.group_id = g.id AND m.ts >= ?"
                " WHERE g.key = ? AND g.stage = ? ORDER BY m.ts", (since, key, stage)).fetchall()
    return [{"ts": r["ts"], "seconds": round(r["seconds"], 1), **cpu_reading(r["cpu_s"], r["seconds"], cores),
             "memory_mb": round(r["memory_mb"]), "read_mb": round(r["read_bytes"] / _MB, 2),
             "write_mb": round(r["write_bytes"] / _MB, 2), "processes": r["processes"]} for r in rows]
