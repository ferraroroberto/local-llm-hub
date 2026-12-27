"""Trend, list and curve queries over the session database, for the Code tab.

Context % and session length are read from the user's own sessions; a sub-agent runs in its
own window, so only its cost joins the session that spawned it, and a program's one-shot
completion (``Session.one_shot``) counts towards cost alone. A turn with no known context
% is counted as unknown and left out of every median, peak and share. Days are UTC, like the
rest of the Code tab. Prompt and reply text is never selected here.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Any, Dict, List, Optional, Tuple

from src.usage.sessions.context_window import THRESHOLDS
from src.usage.sessions.store import STORE
from src.usage.usage_charts import MAX_DAILY_DAYS, bucket_label, bucket_plan
from src.usage.usage_common import period_since, today_utc

RECENT_SESSIONS = 30


def _iso(epoch: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat() if epoch is not None else None


def _median(values: List[float]) -> Optional[float]:
    return round(median(values), 1) if values else None


def _context(pcts: List[float], unknown: int) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "median_pct": _median(pcts),
        "peak_pct": max(pcts) if pcts else None,
        "known_turns": len(pcts),
        "unknown_turns": unknown,
    }
    for mark in THRESHOLDS:
        out[f"above_{mark}_share"] = (
            round(100 * sum(p > mark for p in pcts) / len(pcts), 1) if pcts else None
        )
    return out


# One filter for every query, "all" standing for no filter, so no SQL is assembled from a value.
_FILTER = (
    "t.ts >= ? AND (? = 'all' OR s.agent = ?) AND (? = 'all' OR t.model = ?)"
    " AND (? = 'all' OR s.project_key = ?)"
)
_TURNS_SQL = (
    "SELECT t.session, s.parent_id, s.one_shot, t.ts, t.active_s, t.context_pct, t.cost"
    " FROM turns t JOIN sessions s ON s.id = t.session WHERE " + _FILTER + " ORDER BY t.ts"
)
_RECENT_SQL = (
    "SELECT s.id, s.agent, s.project, s.models, s.started_at, s.ended_at, s.active_s, s.turns,"
    " s.total_tokens, s.cost, s.peak_pct, s.avg_pct, s.unknown_pct_turns, s.turns_above_20,"
    " s.turns_above_30, s.active_s_above_20, s.active_s_above_30, s.compactions,"
    " (SELECT sum(c.cost) FROM sessions c WHERE c.parent_id = s.session_id) AS subagent_cost"
    " FROM sessions s WHERE s.parent_id IS NULL AND NOT s.one_shot AND s.id IN"
    " (SELECT t.session FROM turns t JOIN sessions s ON s.id = t.session WHERE " + _FILTER + ")"
    " ORDER BY s.ended_at DESC LIMIT ?"
)


class _Bucket:
    """What one chart bucket gathers from its turns."""

    def __init__(self) -> None:
        self.pcts: List[float] = []
        self.unknown = 0
        self.cost: Optional[float] = None
        self.unpriced = 0
        self.one_shot = 0
        self.active: Dict[int, float] = {}
        self.turns: Dict[int, int] = {}

    def body(self) -> Dict[str, Any]:
        return {
            **_context(self.pcts, self.unknown),
            "cost": self.cost,
            "unpriced_turns": self.unpriced,
            "one_shot_sessions": self.one_shot,
            "sessions": len(self.active),
            "median_minutes": _median([s / 60 for s in self.active.values()]),
            "median_turns": _median(list(self.turns.values())),
        }


def _options(conn: sqlite3.Connection, agent: str) -> Dict[str, List[Any]]:
    models: Dict[str, int] = {}
    projects: Dict[str, Tuple[str, int]] = {}
    for key, name, names in conn.execute(
        "SELECT project_key, project, models FROM sessions WHERE ? = 'all' OR agent = ?", (agent, agent)
    ):
        projects[key] = (name, projects.get(key, (name, 0))[1] + 1)
        for model in json.loads(names):
            models[model] = models.get(model, 0) + 1
    return {
        "models": sorted(models, key=lambda m: (-models[m], m)),
        "projects": [
            {"key": k, "name": projects[k][0]}
            for k in sorted(projects, key=lambda k: (-projects[k][1], k))
        ],
    }


def _recent(conn: sqlite3.Connection, params: List[Any]) -> List[Dict[str, Any]]:
    rows = conn.execute(_RECENT_SQL, [*params, RECENT_SESSIONS])
    names = [d[0] for d in rows.description]
    out = []
    for row in rows:
        item = dict(zip(names, row))
        item["models"] = json.loads(item["models"])
        item["started_at"], item["ended_at"] = _iso(item["started_at"]), _iso(item["ended_at"])
        out.append(item)
    return out


def _database_state(conn: sqlite3.Connection) -> Dict[str, Any]:
    row = conn.execute("SELECT value FROM meta WHERE key = 'refresh'").fetchone()
    state = json.loads(row[0]) if row else {}
    # Rows exist before the first full pass ends: figures from them are partial, and say so.
    return {
        "state": "complete" if row else "building",
        "refreshed_at": _iso(state.get("refreshed_at")),
        "notes": state.get("notes", {}),
    }


def get_trends(period: str, agent: str = "all", model: str = "all", project: str = "all") -> Dict[str, Any]:
    """Chart buckets, totals, filter options and recent sessions for one choice of filters."""
    conn = STORE.reader()
    if conn is None:
        return {"database": {"state": "empty", "refreshed_at": None, "notes": {}, "problem": STORE.problem()}}
    with closing(conn):
        conn.execute("BEGIN")  # one consistent view while a refresh writes
        first = conn.execute("SELECT min(ts) FROM turns").fetchone()[0]
        first_day = datetime.fromtimestamp(first, tz=timezone.utc).date() if first else None
        unit, starts, to_bucket = bucket_plan(period, today_utc(), first_day)
        # The totals and the session list keep the period's own window; the
        # bars reach further back.
        today = today_utc()
        scope = today - timedelta(days=MAX_DAILY_DAYS - 1) if period == "today" else period_since(period)
        since = _epoch(scope) if scope else 0.0
        earliest = min(since, _epoch(starts[0])) if starts else since
        params = [since, agent, agent, model, model, project, project]
        buckets = {start: _Bucket() for start in starts}
        total = _Bucket()
        home: Dict[int, date] = {}
        for session, parent, one_shot, ts, active_s, pct, cost in conn.execute(_TURNS_SQL, [earliest, *params[1:]]):
            start = to_bucket(datetime.fromtimestamp(ts, tz=timezone.utc).date())
            bucket = buckets.get(start)
            scoped = total if ts >= since else None
            accs = [a for a in (bucket, scoped) if a is not None]
            for acc in accs:
                if cost is None:
                    acc.unpriced += 1
                else:
                    acc.cost = (acc.cost or 0.0) + cost
            if parent is not None:
                continue
            if one_shot:
                for acc in accs:
                    acc.one_shot += 1
                continue
            for acc in accs:
                if pct is None:
                    acc.unknown += 1
                else:
                    acc.pcts.append(pct)
            # A session that spans buckets has one length, counted where it began.
            homed = buckets[home.setdefault(session, start)] if bucket is not None else None
            for acc in [a for a in (homed, scoped) if a is not None]:
                acc.active[session] = acc.active.get(session, 0.0) + active_s
                acc.turns[session] = acc.turns.get(session, 0) + 1
        return {
            "bucket": unit,
            "series": [{"label": bucket_label(unit, b), **buckets[b].body()} for b in starts],
            "totals": total.body(),
            "options": _options(conn, agent),
            "sessions": _recent(conn, params),
            "database": {**_database_state(conn), "problem": STORE.problem()},
        }


def _epoch(day: date) -> float:
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp()


def get_curve(session: int) -> Optional[Dict[str, Any]]:
    """One session's context curve, turn by turn; None when it is not in the database."""
    conn = STORE.reader()
    if conn is None:
        return None
    with closing(conn):
        head = conn.execute("SELECT agent, project FROM sessions WHERE id = ?", (session,)).fetchone()
        if head is None:
            return None
        rows = conn.execute(
            "SELECT ts, model, active_s, context_tokens, context_window, context_pct, cost, compactions"
            " FROM turns WHERE session = ? ORDER BY ord", (session,),
        )
        names = [d[0] for d in rows.description]
        turns = [dict(zip(names, row)) for row in rows]
    for turn in turns:
        turn["ts"] = _iso(turn["ts"])
    return {"agent": head[0], "project": head[1], "turns": turns}
