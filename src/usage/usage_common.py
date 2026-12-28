"""Shared substrate for every vendor's usage parser (Claude/Codex/Copilot/AgentsView).

``codex_usage.py``, ``copilot_usage.py``, ``agentsview_usage.py`` and
``claude_code_otel.py`` all need the same record shape, mtime-cache wrapper,
and small parsing/display helpers (``UsageRecord``, ``FileStats``,
``load_cached``, ``encode_project_key``, ``project_pretty``, ``parse_iso_ts``,
``model_display``, ``period_since``, ``today_utc``) that ``code_usage.py``
(Claude JSONL parsing + the ``get_summary`` aggregation API) also uses — this
module is the one, explicit, public-named home for that shared contract so a
change inside one parser can't silently break the others.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterator, List, Optional, Tuple

if TYPE_CHECKING:
    from src.usage.sessions.turns import SessionBuilder

_log = logging.getLogger(__name__)


def iter_jsonl(path: Path) -> Iterator[Any]:
    """Yield each decoded JSON line of ``path``, skipping blank and corrupt lines.

    The one JSONL read loop every vendor parser shares. Undecodable bytes are
    replaced rather than raised. ``OSError`` from opening or reading
    propagates, so a caller's ``except OSError`` still sees an unreadable file.
    """
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


@dataclass
class UsageRecord:
    """One usage record: one model call, however many transcript entries it was written as.

    Shared across vendors: Claude Code records carry
    ``vendor="claude"``; Codex records (from ``codex_usage.py``) carry
    ``vendor="codex"``.  The two trailing fields have defaults so the
    Claude parser, which never sets them, is unaffected.
    """

    session_id: str
    project_key: str       # encoded dir name, e.g. "E--automation-local-llm-hub"
    project_name: str      # pretty-printed project name
    model: str
    ts: datetime
    input_tokens: int      # net new prompt tokens (Codex: incl. cached subset)
    output_tokens: int
    cache_creation_tokens: int
    cache_read_tokens: int
    # Codex-only: reasoning tokens, a *subset* of output_tokens (never added).
    reasoning_output_tokens: int = 0
    vendor: str = "claude"
    # Copilot: exact billed USD for this record (AI Credits, not a
    # rate-table estimate) — usage_pricing.record_costs() returns this
    # directly rather than pricing tokens against a $/Mtok table.
    # AgentsView-sourced vendors reuse this field for AgentsView's reported
    # cost.
    credits_usd: float = 0.0
    # Aggregation weight: 1 for a real parsed call; a code_usage_history
    # synthetic rollup row carries the N calls it summarises.
    requests: int = 1
    # Claude Code writes one transcript entry per content block, each repeating the
    # call's usage: how many entries this call was, and their summed output. The
    # history rebuild compares those per-entry sums with what was stored.
    entries: int = 1
    entries_output_tokens: int = 0
    # (UTC day, output) of the entries written after midnight of the call's day:
    # the per-entry sums put each on its own day.
    later_day_entries: Tuple[Tuple[str, int], ...] = ()


@dataclass
class FileStats:
    """Cached parse result for one JSONL file."""

    mtime: float
    entries: List["UsageRecord"]


def load_cached(
    path: Path,
    cache: Dict[str, FileStats],
    parse_fn: Callable[[Path], List["UsageRecord"]],
) -> List["UsageRecord"]:
    """Return cached records for ``path``, re-parsing via ``parse_fn`` only
    when the file's mtime has changed since the last call.

    Shared by the Claude/Codex/Copilot(CLI)/Copilot(VS Code) usage parsers.
    It is the "stat mtime -> compare to cached FileStats.mtime -> reparse if
    changed -> store -> return" wrapper; the parsers differ only in which
    cache dict and parse function they pass.
    """
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return []

    key = str(path)
    cached = cache.get(key)
    if cached is not None and cached.mtime == mtime:
        return cached.entries

    entries = parse_fn(path)
    cache[key] = FileStats(mtime=mtime, entries=entries)
    return entries


def load_captured(
    path: Path,
    cache: Dict[str, FileStats],
    agent: str,
    parse_fn: Callable[[Path, Optional["SessionBuilder"]], List["UsageRecord"]],
) -> List["UsageRecord"]:
    """:func:`load_cached` for a transcript the session database also stores.

    One parse serves both: when the database lacks this version of the file,
    ``parse_fn`` gets a builder to feed turns into as it reads, otherwise
    ``None``. A file already in memory is read again only for a database that
    lost it (deleted, or rebuilt).
    """
    from src.usage.sessions.store import STORE, signature_of
    from src.usage.sessions.turns import SessionBuilder

    try:
        stat = path.stat()
    except OSError:
        return []
    key, signature = str(path), signature_of(stat)
    if not STORE.wants(key, signature):
        return load_cached(path, cache, lambda p: parse_fn(p, None))
    turns = SessionBuilder()
    entries = parse_fn(path, turns)
    cache[key] = FileStats(mtime=stat.st_mtime, entries=entries)
    STORE.put(key, agent, signature, turns.finish())
    return entries


def parse_iso_ts(raw: Optional[str]) -> datetime:
    """Parse an ISO-8601 timestamp (bare, ``Z``-suffixed, or offset-aware);
    fall back to ``now()`` on any failure.

    Shared by the Claude/Codex/Copilot/AgentsView usage parsers so one exception
    set and one ``Z`` normalization apply, and the same malformed timestamp is
    handled identically whichever vendor wrote it. ``replace("Z",
    "+00:00")`` (rather than ``rstrip("Z")``) also correctly preserves a
    non-UTC offset already present in the string instead of overwriting it.
    """
    try:
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return datetime.now(tz=timezone.utc)
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def today_utc() -> date:
    """Today's date in UTC — the anchor every period window is measured from."""
    return datetime.now(tz=timezone.utc).date()


def period_since(period: str) -> Optional[date]:
    """Return the earliest date (UTC) that belongs to ``period``, or None for all-time.

    Shared by ``code_usage.get_summary`` and ``claude_code_otel``'s per-period
    rollup, which must agree on where a window starts or the OTel top-up would
    cover a different span than the records it tops up.
    """
    today = today_utc()
    if period == "today":
        return today
    if period == "week":
        return today - timedelta(days=6)
    if period == "month":
        return today - timedelta(days=29)
    # "all"
    return None


def encode_project_key(path: str) -> str:
    """Encode a raw filesystem path into the project-key form Claude Code uses.

    ``<drive>:\\<root>\\<repo>`` → ``<drive>--<root>-<repo>``.
    Shared so Codex records (whose source carries a raw ``cwd``) group under
    the same key as Claude records for the same project.
    """
    return path.replace(":\\", "--").replace("\\", "-").replace("/", "-")


_WORKSPACE_ROOT_SEGMENT = "automation"


def project_pretty(key: str) -> str:
    """Turn an encoded project key into a readable name.

    Drops the drive-letter prefix, then collapses the shared ``automation``
    workspace-root segment so the per-project table reads as the folder name
    and fits on mobile without horizontal scroll::

        <drive>--automation-<repo>       → <repo>
        <drive>--automation              → automation   (the workspace root itself)
        <drive>--Users-<user>--some-path → some-path    (not under automation: unchanged)
    """
    # Drop the drive-letter prefix (up to and including the first "--").
    parts = key.split("--", 1)
    tail = parts[-1] if len(parts) > 1 else key
    # Projects live under <drive>:\automation\<name>; show just <name>. The bare
    # workspace root keeps its own name.
    prefix = _WORKSPACE_ROOT_SEGMENT + "-"
    if tail.startswith(prefix):
        return tail[len(prefix):]
    return tail


def model_display(model: str) -> str:
    """Shorten model IDs to a human-readable label.

    Claude families collapse to Fable / Opus / Sonnet / Haiku.  Codex
    (OpenAI) ids pass through with a readable label (``gpt-5.5`` →
    ``GPT-5.5``, ``gpt-5.5-pro`` → ``GPT-5.5 Pro``) rather than being
    forced into a Claude family.  Anything else is returned verbatim.
    """
    m = model.lower()
    if "fable" in m:
        return "Fable"
    if "opus" in m:
        return "Opus"
    if "sonnet" in m:
        return "Sonnet"
    if "haiku" in m:
        return "Haiku"
    if m.startswith("gpt"):
        return model.upper().replace("-PRO", " Pro")
    return model
