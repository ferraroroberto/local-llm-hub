"""Bring the session database up to date with every agent's local data.

Claude Code, Codex and Pi are captured by their usage parsers' own walk, so a refresh is
that walk (warm caches make it a directory scan) plus the rows of deleted transcripts.
Copilot is never parsed here: its requests are read from github-copilot-usage's read model.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Dict, List

from src.concurrency.pools import HEAVY_READ, run_on
from src.fsio.runtime_files import read_sqlite
from src.runtime_data import runtime_db_path
from src.snapshots.read_snapshot import ReadSnapshot
from src.usage.sessions.context_window import canonical_model
from src.usage.sessions.store import STORE
from src.usage.sessions.turns import Session, Turn
from src.usage.usage_common import encode_project_key, parse_iso_ts, project_pretty

_log = logging.getLogger(__name__)

COPILOT_DB_ENV = "LLM_HUB_COPILOT_READ_MODEL_PATH"
COPILOT_SOURCE = "github-copilot-usage"
# The read model's schema this reader knows; another version is reported, never guessed at.
_COPILOT_SCHEMA = 2
_REFRESH_MAX_AGE_S = 60.0  # a trend read past this starts a refresh behind the reply

_refresh_lock = threading.Lock()


def copilot_db_path() -> Path:
    return runtime_db_path("github-copilot-usage", "read_model.sqlite3", env_var=COPILOT_DB_ENV)


def _copilot_sessions(conn: sqlite3.Connection) -> List[Session]:
    sessions: Dict[str, Session] = {}
    rows = conn.execute(
        "SELECT session_id, project_key, project_name, project_path, ts, message, model,"
        " prompt_tokens, cache_read_tokens, cache_write_tokens, completion_tokens, credits,"
        " context_tokens, elapsed_ms FROM records WHERE counted = 1 ORDER BY ts_epoch, ord"
    )
    for (sid, key, name, path, ts, message, model, prompt, cache_read, cache_write, output,
         credits, context, elapsed) in rows:
        session = sessions.get(sid)
        if session is None:
            folder = str(path or "")
            # The drive letter's case differs between the two apps; the project is the same.
            project_key = encode_project_key(folder[:1].upper() + folder[1:]) if folder else key
            session = sessions[sid] = Session(
                sid, "copilot", project_key, project_pretty(project_key) if folder else name, []
            )
        canonical = canonical_model(model)
        if canonical not in session.models:
            session.models.append(canonical)
        session.turns.append(Turn(
            ts=parse_iso_ts(ts), prompt=message or None, reply=None, model=canonical, calls=1,
            # prompt_tokens there is uncached input plus cache write.
            input_tokens=max((prompt or 0) - (cache_write or 0), 0),
            cache_read_tokens=cache_read or 0, cache_write_tokens=cache_write or 0,
            output_tokens=output or 0, cost=credits / 100 if credits is not None else None,
            context_tokens=context, active_s=(elapsed or 0) / 1000,
            compactions=None,  # not recorded there
        ))
    return list(sessions.values())


def _import_copilot() -> None:
    """Copy Copilot's requests over when its read model holds a newer scan. Raises when unreadable."""
    path = copilot_db_path()
    if not path.exists():
        raise FileNotFoundError("github-copilot-usage has no read model on this machine")
    with closing(read_sqlite(path, timeout=5.0)) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version != _COPILOT_SCHEMA:
            raise ValueError(f"read model schema {version}, expected {_COPILOT_SCHEMA}")
        conn.execute("BEGIN")
        token = conn.execute("SELECT value FROM meta WHERE key = 'scan'").fetchone()
        if token is None:
            raise ValueError("the read model holds no finished scan")
        if STORE.wants(COPILOT_SOURCE, token[0]):
            STORE.put(COPILOT_SOURCE, "copilot", token[0], _copilot_sessions(conn))


def refresh() -> dict:
    """One full refresh: walk, import Copilot, drop deleted transcripts. Blocking, one at a time."""
    from src.usage import code_usage, codex_usage, pi_usage

    with _refresh_lock:
        started = time.monotonic()
        STORE.begin()
        code_usage._claude_records()
        codex_usage.all_records()
        pi_usage.all_records()
        notes: Dict[str, str] = {}
        try:
            _import_copilot()
        except (sqlite3.Error, OSError, ValueError) as exc:
            notes["copilot"] = str(exc)
        roots = {
            "claude": code_usage._CLAUDE_PROJECTS_DIR,
            "codex": codex_usage._CODEX_SESSIONS_DIR,
            "pi": pi_usage._PI_SESSIONS_DIR,
        }
        # A missing root is an unread source, not proof that its transcripts were deleted.
        present = {agent for agent, root in roots.items() if root.is_dir()}
        STORE.flush()
        dropped = STORE.prune(lambda key, agent: agent in present and not Path(key).exists())
        STORE.complete(notes)
        took = time.monotonic() - started
        _log.info("ℹ️ session database refreshed in %.1fs (%d sources dropped)", took, dropped)
        return {"finished_at": datetime.now().astimezone().isoformat()}


async def _fetch() -> dict:
    return await run_on(HEAVY_READ, refresh)


REFRESH: ReadSnapshot[dict] = ReadSnapshot("session database", _fetch, max_age_s=_REFRESH_MAX_AGE_S)
