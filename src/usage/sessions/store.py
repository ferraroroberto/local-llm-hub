"""The session database: ``sessions.sqlite3`` in the hub's runtime data, rebuildable from transcripts.

``sources`` is the manifest: one row per transcript with the signature (mtime and size) of
what was parsed. The usage parsers' one walk (``usage_common.load_cached``) asks
:meth:`SessionStore.wants` for each file; a new or changed one is parsed with a
:class:`~src.usage.sessions.turns.SessionBuilder` and its rows are replaced. Deleting the file
is always safe: the next walk parses everything again.

A corrupt file, or one of another schema version, is moved aside (one ``.bad`` copy is kept)
and rebuilt. When the file cannot be used at all, capture stops and ``status()`` says why;
the Code tab's totals never depend on it.

The database holds conversation text, so it stays on this machine: it lives outside the
repository and no route serves its text columns.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.fsio.runtime_files import connect_sqlite, make_dirs, read_sqlite
from src.runtime_data import runtime_db_path
from src.usage.sessions.context_window import THRESHOLDS
from src.usage.sessions.turns import Session, Turn

_log = logging.getLogger(__name__)

DB_ENV = "LLM_HUB_SESSIONS_DB_PATH"
# Bump when the tables, the turn rules or the window table change: the file is then rebuilt.
SCHEMA_VERSION = 1
# Files parsed before their rows are committed together: one commit per file would dominate a rebuild.
_BATCH_FILES = 200
# Text held in memory before a commit, whatever the file count.
_BATCH_CHARS = 32_000_000
# After the file proved unusable, how long capture stays off before it is tried again.
_RETRY_S = 600.0

_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE sources (
    id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, agent TEXT NOT NULL,
    signature TEXT NOT NULL, parsed_at REAL NOT NULL
);
CREATE TABLE sessions (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    session_id TEXT NOT NULL, parent_id TEXT, agent TEXT NOT NULL,
    project_key TEXT NOT NULL, project TEXT NOT NULL, models TEXT NOT NULL,
    started_at REAL NOT NULL, ended_at REAL NOT NULL, active_s REAL NOT NULL,
    turns INTEGER NOT NULL, total_tokens INTEGER NOT NULL,
    cost REAL, unpriced_turns INTEGER NOT NULL,
    peak_pct REAL, avg_pct REAL, unknown_pct_turns INTEGER NOT NULL,
    turns_above_20 INTEGER, turns_above_30 INTEGER, active_s_above_20 REAL, active_s_above_30 REAL,
    compactions INTEGER, one_shot INTEGER NOT NULL
);
CREATE INDEX sessions_source ON sessions(source_id);
CREATE INDEX sessions_started ON sessions(started_at);
CREATE INDEX sessions_sid ON sessions(session_id);
CREATE INDEX sessions_parent ON sessions(parent_id) WHERE parent_id IS NOT NULL;
CREATE TABLE turns (
    session INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL, ts REAL NOT NULL, active_s REAL NOT NULL, model TEXT NOT NULL,
    calls INTEGER, input_tokens INTEGER, cache_read_tokens INTEGER,
    cache_write_tokens INTEGER, output_tokens INTEGER, cost REAL,
    context_tokens INTEGER, context_window INTEGER, context_pct REAL,
    compactions INTEGER, prompt TEXT, reply TEXT,
    PRIMARY KEY (session, ord)
);
CREATE INDEX turns_trend ON turns(ts, session, model, context_pct, cost, active_s);
"""

_SESSION_COLUMNS = (
    "source_id", "session_id", "parent_id", "agent", "project_key", "project", "models",
    "started_at", "ended_at", "active_s", "turns", "total_tokens", "cost", "unpriced_turns",
    "peak_pct", "avg_pct", "unknown_pct_turns", "turns_above_20", "turns_above_30",
    "active_s_above_20", "active_s_above_30", "compactions", "one_shot",
)
_TURN_COLUMNS = (
    "session", "ord", "ts", "active_s", "model", "calls", "input_tokens", "cache_read_tokens",
    "cache_write_tokens", "output_tokens", "cost", "context_tokens", "context_window",
    "context_pct", "compactions", "prompt", "reply",
)


def _insert(table: str, columns: Tuple[str, ...]) -> str:
    return f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})"


_INSERT_SESSION = _insert("sessions", _SESSION_COLUMNS)
_INSERT_TURN = _insert("turns", _TURN_COLUMNS)


def db_path() -> Path:
    """The database's path in the runtime-data folder; resolving it creates nothing."""
    return runtime_db_path("local-llm-hub", "sessions.sqlite3", env_var=DB_ENV)


def _text(value: Optional[str]) -> Optional[str]:
    # A transcript can hold half of a surrogate pair, which SQLite cannot store as UTF-8.
    return value.encode("utf-8", "replace").decode("utf-8") if value is not None else None


def _turn_tokens(t: Turn) -> int:
    return t.input_tokens + t.cache_read_tokens + t.cache_write_tokens + t.output_tokens


def _session_row(source_id: int, s: Session) -> tuple:
    known = [(t.pct, t.active_s) for t in s.turns if t.pct is not None]
    pcts = [p for p, _ in known]
    priced = [t.cost for t in s.turns if t.cost is not None]
    marks = [t.compactions for t in s.turns if t.compactions is not None]
    above_turns = [sum(p > m for p in pcts) if known else None for m in THRESHOLDS]
    above_s = [sum(a for p, a in known if p > m) if known else None for m in THRESHOLDS]
    return (
        source_id, s.session_id, s.parent_id, s.agent, s.project_key, s.project_name,
        json.dumps(s.models), s.turns[0].ts.timestamp(),
        max(t.ts.timestamp() + t.active_s for t in s.turns), sum(t.active_s for t in s.turns),
        len(s.turns), sum(_turn_tokens(t) for t in s.turns),
        sum(priced) if priced else None, len(s.turns) - len(priced),
        max(pcts) if pcts else None, round(sum(pcts) / len(pcts), 1) if pcts else None,
        len(s.turns) - len(known), *above_turns, *above_s,
        sum(marks) if marks else None, int(s.one_shot),
    )


def _turn_row(session: int, ord_: int, t: Turn) -> tuple:
    return (
        session, ord_, t.ts.timestamp(), t.active_s, t.model, t.calls, t.input_tokens,
        t.cache_read_tokens, t.cache_write_tokens, t.output_tokens, t.cost, t.context_tokens,
        t.context_window, t.pct, t.compactions, _text(t.prompt), _text(t.reply),
    )


class SessionStore:
    """The one writer of the session database. Thread-safe; readers use :meth:`reader`."""

    def __init__(self, path: Callable[[], Path] = db_path) -> None:
        self._path = path
        self._lock = threading.RLock()
        self._manifest: Optional[Dict[str, str]] = None  # None: file not opened yet
        self._pending: Dict[str, Tuple[str, str, List[Session]]] = {}
        self._pending_chars = 0
        self._broken: Optional[str] = None
        self._broken_at = 0.0

    # -- capture (called from the parsers' walk) --------------------------------

    def wants(self, key: str, signature: str) -> bool:
        """Whether this version of the file is not stored yet. False while the store is unusable."""
        with self._lock:
            if not self._ready():
                return False
            assert self._manifest is not None
            return self._manifest.get(key) != signature

    def put(self, key: str, agent: str, signature: str, sessions: List[Session]) -> None:
        """Queue one source's sessions, replacing what it held; a file with none is remembered too."""
        with self._lock:
            if not self._ready():
                return
            assert self._manifest is not None
            self._pending[key] = (agent, signature, [s for s in sessions if s.turns])
            self._manifest[key] = signature
            self._pending_chars += sum(
                len(t.prompt or "") + len(t.reply or "") for s in sessions for t in s.turns
            )
            if len(self._pending) >= _BATCH_FILES or self._pending_chars >= _BATCH_CHARS:
                self.flush()

    def flush(self) -> None:
        """Commit what is queued."""
        with self._lock:
            if self._pending and self._ready():
                self._write(self._store_pending)

    # -- refresh ----------------------------------------------------------------

    def begin(self) -> None:
        """Start a refresh: a database deleted while the hub runs is noticed and rebuilt."""
        with self._lock:
            if self._manifest is not None and not self._path().exists():
                self._forget()

    def prune(self, gone: Callable[[str, str], bool]) -> int:
        """Delete every source for which ``gone(key, agent)`` holds; returns how many."""
        with self._lock:
            if not self._ready():
                return 0
            with closing(self._open()) as conn:
                rows = conn.execute("SELECT key, agent FROM sources").fetchall()
        keys = [key for key, agent in rows if gone(key, agent)]
        if keys:
            with self._lock:
                self._write(lambda c: c.executemany("DELETE FROM sources WHERE key = ?", [(k,) for k in keys]))
                for key in keys:
                    (self._manifest or {}).pop(key, None)
        return len(keys)

    def complete(self, notes: Dict[str, str]) -> None:
        """Record that a whole refresh ended, with each source that could not be read."""
        with self._lock:
            self.flush()
            if self._ready():
                state = json.dumps({"refreshed_at": time.time(), "notes": notes})
                self._write(lambda c: c.execute("INSERT OR REPLACE INTO meta VALUES ('refresh', ?)", (state,)))

    # -- read -------------------------------------------------------------------

    def reader(self) -> Optional[sqlite3.Connection]:
        """A read-only connection, or None when there is no usable database yet."""
        path = self._path()
        if not path.exists():
            return None
        conn = read_sqlite(path, timeout=5.0)
        try:
            if conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
                return conn
        except sqlite3.Error as exc:
            _log.info("ℹ️ session database not readable: %s", exc)
        conn.close()
        return None

    def problem(self) -> Optional[str]:
        """Why capture is off, or None while it works."""
        with self._lock:
            return self._broken

    # -- internals --------------------------------------------------------------

    def _forget(self) -> None:
        self._manifest = None
        self._pending.clear()
        self._pending_chars = 0

    def _ready(self) -> bool:
        if self._broken is not None and time.monotonic() - self._broken_at < _RETRY_S:
            return False
        if self._manifest is not None:
            return True
        for attempt in (1, 2):
            try:
                with closing(self._open()) as conn:
                    self._manifest = dict(conn.execute("SELECT key, signature FROM sources"))
                self._broken = None
                return True
            except (sqlite3.Error, OSError, ValueError) as exc:
                if attempt == 2 or not self._rebuildable(exc) or not self._move_aside(exc):
                    self._fail(exc)
                    return False
        return False

    @staticmethod
    def _rebuildable(exc: Exception) -> bool:
        # OperationalError is "locked", "disk full", "cannot open": the file itself may be fine.
        return isinstance(exc, sqlite3.DatabaseError) and not isinstance(exc, sqlite3.OperationalError)

    def _fail(self, exc: Exception) -> None:
        self._forget()
        self._broken = f"{type(exc).__name__}: {exc}"
        self._broken_at = time.monotonic()
        _log.warning("⚠️ session database unusable, capture paused: %s", self._broken)

    def _open(self) -> sqlite3.Connection:
        path = self._path()
        make_dirs(path.parent)
        conn = connect_sqlite(path, timeout=30.0)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            fresh = conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0
            if not fresh and version != SCHEMA_VERSION:
                raise sqlite3.DatabaseError(f"schema version {version}, expected {SCHEMA_VERSION}")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            if fresh:
                # security-exempt: PRAGMA takes no bound parameter; both values are this module's constants
                conn.executescript(f"BEGIN; {_SCHEMA} PRAGMA user_version = {SCHEMA_VERSION}; COMMIT;")
            return conn
        except BaseException:
            conn.close()
            raise

    def _move_aside(self, reason: Exception) -> bool:
        path = self._path()
        try:
            # runtime-write-exempt: both paths sit in the runtime-data folder of db_path()
            path.replace(path.with_name(path.name + ".bad"))
            for suffix in ("-wal", "-shm"):
                # runtime-write-exempt: SQLite's side files of the database just moved
                path.with_name(path.name + suffix).unlink(missing_ok=True)
        except OSError as exc:
            _log.warning("⚠️ session database could not be moved aside: %s", exc)
            return False
        _log.info("ℹ️ session database moved aside and rebuilt: %s", reason)
        return True

    def _write(self, work: Callable[[sqlite3.Connection], Any]) -> None:
        try:
            with closing(self._open()) as conn, conn:
                work(conn)
        except (sqlite3.Error, OSError, ValueError) as exc:
            if self._rebuildable(exc) and self._move_aside(exc):
                self._forget()  # the next walk parses every file again into a new database
            else:
                self._fail(exc)

    def _store_pending(self, conn: sqlite3.Connection) -> None:
        for key, (agent, signature, sessions) in self._pending.items():
            conn.execute("DELETE FROM sources WHERE key = ?", (key,))
            source_id = conn.execute(
                "INSERT INTO sources (key, agent, signature, parsed_at) VALUES (?, ?, ?, ?)",
                (key, agent, signature, time.time()),
            ).lastrowid
            for s in sessions:
                session = conn.execute(_INSERT_SESSION, _session_row(int(source_id or 0), s)).lastrowid
                conn.executemany(_INSERT_TURN, [_turn_row(int(session or 0), i, t) for i, t in enumerate(s.turns)])
        self._pending.clear()
        self._pending_chars = 0


def signature_of(stat: os.stat_result) -> str:
    return f"{stat.st_mtime_ns}:{stat.st_size}"


STORE = SessionStore()
