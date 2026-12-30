"""The audit log of machine actions, and the daily restart cap it is counted from.

An entry is written before its action and closed after it, so an entry with no
outcome is an action whose end nobody saw. The cap counts entries in the same
transaction that writes one, so it survives a hub restart and two requests cannot
both take the last slot.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.fsio.runtime_files import connect_sqlite, make_dirs
from src.runtime_data import runtime_db_path

MAX_RESTARTS_PER_DAY = 3
_DAY_S = 86_400.0
_KEEP_S = 365 * _DAY_S
_SCHEMA = """
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, action TEXT NOT NULL, target TEXT NOT NULL,
    takes_down TEXT NOT NULL, caller TEXT NOT NULL, capped INTEGER NOT NULL,
    ended_ts REAL, outcome TEXT, detail TEXT
);
"""


class CapReached(Exception):
    """The day's Docker and WSL restarts are used up."""


class AuditLog:
    """Thread-safe by construction: every call opens its own short connection."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path

    def _connect(self) -> sqlite3.Connection:
        path = self._path or runtime_db_path("local-llm-hub", "machine_actions.sqlite3",
                                             env_var="LLM_HUB_MACHINE_ACTIONS_DB_PATH")
        make_dirs(path.parent)
        conn = connect_sqlite(path, timeout=5)
        conn.execute(_SCHEMA)
        return conn

    @staticmethod
    def _used(conn: sqlite3.Connection, now: float) -> int:
        return int(conn.execute("SELECT COUNT(*) FROM actions WHERE capped = 1 AND ts > ?", (now - _DAY_S,)).fetchone()[0])

    def restarts_used(self, now: float) -> int:
        """Docker and WSL restarts started in the 24 hours before ``now``."""
        with closing(self._connect()) as conn:
            return self._used(conn, now)

    def begin(self, action: str, target: Dict[str, Any], takes_down: List[str], caller: str, *,
              capped: bool, now: float) -> int:
        """Write the entry and return its id. Raises :class:`CapReached`, or
        ``sqlite3.Error`` / ``OSError`` when it could not be written."""
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if capped and self._used(conn, now) >= MAX_RESTARTS_PER_DAY:
                raise CapReached
            conn.execute("DELETE FROM actions WHERE ts < ?", (now - _KEEP_S,))
            row = conn.execute(
                "INSERT INTO actions (ts, action, target, takes_down, caller, capped) VALUES (?, ?, ?, ?, ?, ?)",
                (now, action, json.dumps(target), json.dumps(takes_down), caller, int(capped)))
            return int(row.lastrowid or 0)

    def finish(self, entry: int, outcome: str, detail: str, now: float) -> None:
        """Close an entry with what the re-read found."""
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE actions SET ended_ts = ?, outcome = ?, detail = ? WHERE id = ?",
                         (now, outcome, detail, entry))

    def recent(self, limit: int = 50) -> List[Dict[str, Any]]:
        """The newest entries first. ``outcome`` is ``None`` for one that was never closed."""
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT id, ts, action, target, takes_down, caller, ended_ts, outcome, detail "
                                "FROM actions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        names = ("id", "at", "action", "target", "takes_down", "caller", "ended_at", "outcome", "detail")
        return [{**dict(zip(names, r)), "target": json.loads(r[3]), "takes_down": json.loads(r[4])} for r in rows]
