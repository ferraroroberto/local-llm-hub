"""Host-side Claude Code usage parser + the Cld tab's ``get_summary`` API.

Reads the JSONL session logs that Claude Code writes under
``~/.claude/projects/<encoded-path>/*.jsonl`` and aggregates them into
summaries suitable for the admin SPA's ``Cld`` tab.

Design constraints:
- **Read-only** — we never modify the JSONL files.
- **Zero subprocesses** — we parse the files ourselves rather than
  shelling out to ``bunx ccusage``.
- **Passive** — nothing runs on the Claude Code request path; the SPA
  polls this module on its own 30 s interval.
- **Mtime cache** — each file is only re-parsed when its mtime changes.
- **Summary snapshot** — one :class:`ReadSnapshot` per ``(period, vendor)``
  answers with the last built summary and its age and rebuilds behind the
  reply, so no read pays the several-second walk over every record.

Token fields used from each model call (the ``assistant`` entries sharing one
``message.id``)::

    message.usage.input_tokens                   # net new prompt tokens
    message.usage.output_tokens                  # generated tokens
    message.usage.cache_creation_input_tokens    # tokens written to cache
    message.usage.cache_read_input_tokens        # tokens served from cache

``total_in`` for display purposes = ``input_tokens + cache_creation_input_tokens``
(both are "charged" in the Pro billing model).  ``cache_read`` is kept
separately so the SPA can show it with a visual distinction.

This module owns Claude JSONL parsing and the cross-vendor ``get_summary``
orchestration API only. The record shape and small parsing helpers
shared with the Codex/Copilot/AgentsView parsers live in ``usage_common.py``;
the per-vendor $/Mtok pricing tables in ``usage_pricing.py``; the chart
time-series/period-comparison bucketing in ``usage_charts.py``.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from src.concurrency.pools import HEAVY_READ, run_on
from src.snapshots.read_snapshot import ReadSnapshot
from src.usage.sessions.store import STORE
from src.usage.sessions.turns import SessionBuilder, feed_claude
from src.usage.usage_charts import (
    MAX_DAILY_DAYS,
    bucket_unit,
    build_prev_totals,
    build_time_series,
)
from src.usage.usage_common import (
    FileStats,
    UsageRecord,
    iter_jsonl,
    load_captured,
    model_display,
    parse_iso_ts,
    period_since,
    project_pretty,
    today_utc,
)
from src.usage.usage_pricing import record_costs

_log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

_CLAUDE_PROJECTS_DIR: Path = Path.home() / ".claude" / "projects"

# How many recent sessions to return in the summary.
_MAX_RECENT_SESSIONS = 15


# ---------------------------------------------------------------------------
# File-level mtime cache (module-level singleton)
# ---------------------------------------------------------------------------

_file_cache: Dict[str, FileStats] = {}
# One walk at a time: a second cold reader waits and then finds the cache warm,
# instead of parsing every transcript again beside the first.
_walk_lock = threading.Lock()


def _utc_day(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).date().isoformat()


def _parse_jsonl_file(
    path: Path, project_key: str, turns: Optional[SessionBuilder] = None
) -> List[UsageRecord]:
    """Parse one JSONL file into one record per model call; feed its turns to ``turns`` when given.

    Entries sharing a ``message.id`` are one call. Only the output grows from one
    to the next, as the reply streams, so the call keeps the largest.
    """
    records: List[UsageRecord] = []
    calls: Dict[str, UsageRecord] = {}
    is_subagent = path.parent.name == "subagents"
    if turns is not None and is_subagent:
        turns.parent_id = path.parent.parent.name
    try:
        for obj in iter_jsonl(path):
            if turns is not None:
                feed_claude(turns, obj)

            if obj.get("type") != "assistant":
                continue

            msg = obj.get("message") or {}
            usage = msg.get("usage") or {}
            if not usage:
                continue

            call_id = msg.get("id")
            record = calls.get(call_id) if call_id else None
            output = int(usage.get("output_tokens") or 0)
            if record is not None:
                record.entries += 1
                record.entries_output_tokens += output
                record.output_tokens = max(record.output_tokens, output)
                day = _utc_day(parse_iso_ts(obj.get("timestamp", "")))
                if day != _utc_day(record.ts):
                    record.later_day_entries += ((day, output),)
            else:
                record = UsageRecord(
                    session_id=obj.get("sessionId") or str(path.stem),
                    project_key=project_key,
                    project_name=project_pretty(project_key),
                    model=msg.get("model") or "unknown",
                    # Timestamp — fall back gracefully.
                    ts=parse_iso_ts(obj.get("timestamp", "")),
                    input_tokens=int(usage.get("input_tokens") or 0),
                    output_tokens=output,
                    cache_creation_tokens=int(
                        usage.get("cache_creation_input_tokens") or 0
                    ),
                    cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
                    entries_output_tokens=output,
                )
                records.append(record)
                if call_id:
                    calls[call_id] = record
            if turns is not None and record.model != "<synthetic>":
                # Every entry is fed: the later ones carry the turn's time and final output.
                turns.call(
                    replace(
                        record,
                        session_id=path.stem if is_subagent else record.session_id,
                        ts=parse_iso_ts(obj.get("timestamp", "")),
                    ),
                    call_id,
                    own_context=is_subagent or not obj.get("isSidechain"),
                )
    except OSError as exc:
        _log.warning("⚠️ code_usage: cannot read %s: %s", path, exc)
    return records


def _load_file(path: Path, project_key: str) -> List[UsageRecord]:
    """Return cached records, re-parsing only when the file has changed."""
    return load_captured(
        path, _file_cache, "claude", lambda p, turns: _parse_jsonl_file(p, project_key, turns)
    )


def _claude_records() -> List[UsageRecord]:
    """Scan all Claude Code project JSONL files and return every usage record."""
    with _walk_lock:
        records = _walk_claude_projects()
        STORE.flush()
    return records


def _walk_claude_projects() -> List[UsageRecord]:
    records: List[UsageRecord] = []

    if not _CLAUDE_PROJECTS_DIR.exists():
        return records

    try:
        project_dirs = [p for p in _CLAUDE_PROJECTS_DIR.iterdir() if p.is_dir()]
    except OSError as exc:
        _log.warning("⚠️ code_usage: cannot list %s: %s", _CLAUDE_PROJECTS_DIR, exc)
        return records

    for proj_dir in project_dirs:
        project_key = proj_dir.name
        try:
            jsonl_files = list(proj_dir.glob("*.jsonl"))
            # Newer Claude Code also writes per-session directories holding
            # sub-agent transcripts (projects/<proj>/<session>/subagents/
            # agent-*.jsonl, same line format) — the Task-tool usage that
            # the flat files never carried (the OTel receiver's blind spot, now partially
            # local). Lines carry the parent sessionId so they group with
            # their session where present.
            jsonl_files += list(proj_dir.glob("*/subagents/agent-*.jsonl"))
        except OSError:
            continue
        for jf in jsonl_files:
            records.extend(_load_file(jf, project_key))

    return records


_VALID_VENDORS = {"claude", "codex", "copilot", "all"}  # native set + "all"


def is_valid_vendor(vendor: str) -> bool:
    """Native vendors/"all" plus the curated AgentsView vendors.

    ``KNOWN_VENDORS`` (e.g. ``agy``) stay valid even while AgentsView is
    down or absent — their history rollups remain queryable.  Snapshot-only
    lookups, no network, so this is safe on the router's validation path.
    """
    if vendor in _VALID_VENDORS:
        return True
    from src.usage import agentsview_usage
    return (
        vendor in agentsview_usage.KNOWN_VENDORS
        or vendor in agentsview_usage.discovered_vendors()
    )


def _gather_records(vendor: str = "all") -> List[UsageRecord]:
    """Return usage records for the requested vendor(s).

    ``vendor`` is ``claude | codex | copilot | all`` or an AgentsView-sourced
    agent slug.  Vendor modules are imported lazily so they can
    import shared helpers from this module without a cycle.
    """
    records: List[UsageRecord] = []
    if vendor in ("all", "claude"):
        records.extend(_claude_records())
    if vendor in ("all", "codex"):
        from src.usage import codex_usage
        records.extend(codex_usage.all_records())
    if vendor in ("all", "copilot"):
        from src.usage import copilot_usage
        records.extend(copilot_usage.all_records())
    if vendor == "all" or vendor not in _VALID_VENDORS:
        # AgentsView gap-fill vendors (never claude/codex/copilot — the
        # client excludes natives at the source, so "all" can't double-count).
        from src.usage import agentsview_usage
        av = agentsview_usage.all_records()
        if vendor != "all":
            av = [r for r in av if r.vendor == vendor]
        records.extend(av)
    return records


# ---------------------------------------------------------------------------
# Public API — aggregation helpers
# ---------------------------------------------------------------------------


_VALID_PERIODS = {"today", "week", "month", "all"}


_OTEL_UNTRACKED_KEY = "otel-untracked"
_OTEL_FIELD_MAP = {
    "input": "input_tokens",
    "output": "output_tokens",
    "cache_read": "cache_read_tokens",
    "cache_creation": "cache_creation_tokens",
}


def _otel_delta_records(records: List[UsageRecord]) -> List[UsageRecord]:
    """Claude usage the transcript sources never saw.

    Sessions bridged through claude.ai/code export OTel metrics but
    write no usage records to the local JSONL transcripts, so the OTel store
    is a superset of the transcript view whenever telemetry is enabled.  Per
    ``(day, model family)``, any per-field OTel excess over the claude
    records already gathered (live + history) becomes one synthetic record:
    ``vendor="claude"``, project ``(untracked)`` (OTel carries no project or
    session attribution), ``requests=0`` (no request count in the token
    metrics — token/cost tiles stay accurate, the requests tile only counts
    transcript-sourced calls).

    Recomputed from ``claude_code_otel``'s own persisted store on every call
    and **never folded into code_usage_history** — persisting a derived
    delta alongside its inputs would double-count when the inputs shift
    (e.g. partial pruning of a day).  Never raises.
    """
    try:
        from src.usage import claude_code_otel
        otel_rows = claude_code_otel.get_usage_summary("all")["rows"]
    except Exception as exc:  # noqa: BLE001 — OTel store must never break the tab
        _log.warning("⚠️ code_usage: OTel delta unavailable: %s", exc)
        return []
    if not otel_rows:
        return []

    otel: Dict[Tuple[str, str], Dict[str, int]] = {}
    for row in otel_rows:
        key = (row["date"], model_display(str(row.get("model") or "unknown")))
        acc = otel.setdefault(key, {f: 0 for f in _OTEL_FIELD_MAP.values()})
        for src_field, dst_field in _OTEL_FIELD_MAP.items():
            acc[dst_field] += int(row.get(src_field) or 0)

    covered: Dict[Tuple[str, str], Dict[str, int]] = {}
    for r in records:
        if r.vendor != "claude":
            continue
        key = (r.ts.astimezone(timezone.utc).date().isoformat(), model_display(r.model))
        acc = covered.setdefault(key, {f: 0 for f in _OTEL_FIELD_MAP.values()})
        acc["input_tokens"] += r.input_tokens
        acc["output_tokens"] += r.output_tokens
        acc["cache_read_tokens"] += r.cache_read_tokens
        acc["cache_creation_tokens"] += r.cache_creation_tokens

    out: List[UsageRecord] = []
    for (day, family), sums in otel.items():
        have = covered.get((day, family), {})
        delta = {
            f: max(sums[f] - have.get(f, 0), 0)
            for f in _OTEL_FIELD_MAP.values()
        }
        if not any(delta.values()):
            continue
        d = date.fromisoformat(day)
        out.append(
            UsageRecord(
                session_id=f"otel:{day}",
                project_key=_OTEL_UNTRACKED_KEY,
                project_name="(untracked)",
                model=family,
                ts=datetime(d.year, d.month, d.day, 12, tzinfo=timezone.utc),
                input_tokens=delta["input_tokens"],
                output_tokens=delta["output_tokens"],
                cache_creation_tokens=delta["cache_creation_tokens"],
                cache_read_tokens=delta["cache_read_tokens"],
                vendor="claude",
                requests=0,
            )
        )
    return out


_COST_FIELDS = ("input_cost", "output_cost", "cache_read_cost")


def _blank_counts(with_cost: bool = False) -> dict:
    counts = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_tokens": 0,
        "cache_read_tokens": 0,
        "reasoning_output_tokens": 0,
        "requests": 0,
    }
    if with_cost:
        counts.update({f: 0.0 for f in _COST_FIELDS})
    return counts


def _add_record(acc: dict, r: UsageRecord, with_cost: bool = False) -> None:
    """Fold one record's token counts (and, optionally, its equivalent API
    cost) into ``acc``."""
    acc["input_tokens"] += r.input_tokens
    acc["output_tokens"] += r.output_tokens
    acc["cache_creation_tokens"] += r.cache_creation_tokens
    acc["cache_read_tokens"] += r.cache_read_tokens
    acc["reasoning_output_tokens"] += r.reasoning_output_tokens
    acc["requests"] += r.requests
    if with_cost:
        for field, cost in zip(_COST_FIELDS, record_costs(r)):
            acc[field] += cost


def _group(records, key_fn, head_fn, *, with_cost: bool = False) -> dict:
    """Accumulate ``records`` into one row per ``key_fn(record)``.

    A row opens with ``head_fn(first record)`` (its identifying fields), then
    the token counts, then the cost fields when ``with_cost``. The one place a
    rollup change lands, so no breakdown can drift from the others.
    """
    groups: dict = {}
    for r in records:
        key = key_fn(r)
        row = groups.get(key)
        if row is None:
            row = groups[key] = {**head_fn(r), **_blank_counts(with_cost)}
        _add_record(row, r, with_cost)
    return groups


def _by_requests(groups: dict) -> list:
    return sorted(groups.values(), key=lambda x: x["requests"], reverse=True)


def _summary_records(vendor: str) -> List[UsageRecord]:
    """Every record the summary reads: live parsers, history and OTel top-up."""
    records = _gather_records(vendor)
    # Durable daily rollups: fold what the parsers see right now into
    # the on-disk snapshot, then extend with synthetic records for days the
    # sources have already pruned (Claude Code deletes transcripts after
    # ~30 days) — "All" keeps growing instead of silently equalling "Month".
    from src.usage import code_usage_history as _history
    _history.update_from_records(records)
    records = records + _history.synthetic_records(records, vendor)
    # Claude sessions bridged through claude.ai/code write no usage to the
    # local transcripts at all — the hub's OTel receiver is the only
    # channel that sees them. Top the Claude picture up with per-(day, model)
    # deltas vs everything above; recomputed each call from OTel's own
    # durable store, deliberately NOT persisted into the history snapshot.
    if vendor in ("all", "claude"):
        records = records + _otel_delta_records(records)
    return records


def _recent_sessions(records: List[UsageRecord]) -> List[dict]:
    """The newest sessions across all time, newest first."""
    # first/last stay datetimes until the cut: formatting every record's
    # timestamp to compare strings was ~40% of a warm build.
    session_map: Dict[Tuple[str, str], dict] = {}
    for r in records:
        k = (r.project_key, r.session_id)
        s = session_map.get(k)
        if s is None:
            s = session_map[k] = {
                "session_id": r.session_id,
                "project_key": r.project_key,
                "project": r.project_name,
                "model": r.model,
                "first_ts": r.ts,
                "last_ts": r.ts,
                **_blank_counts(),
            }
        _add_record(s, r)
        if r.ts < s["first_ts"]:
            s["first_ts"] = r.ts
        if r.ts > s["last_ts"]:
            s["last_ts"] = r.ts
        s["model"] = r.model

    sessions_sorted = sorted(
        session_map.values(), key=lambda x: x["last_ts"], reverse=True
    )
    recent_sessions = sessions_sorted[:_MAX_RECENT_SESSIONS]
    for s in recent_sessions:
        s["first_ts"] = s["first_ts"].isoformat()
        s["last_ts"] = s["last_ts"].isoformat()
    return recent_sessions


def _breakdowns(period_records: List[UsageRecord]) -> Dict[str, list]:
    """The period's per-model, per-project and per-vendor rows."""
    return {
        "by_model": _by_requests(_group(
            period_records,
            lambda r: model_display(r.model),
            lambda r: {"model": model_display(r.model)},
        )),
        "by_project": _by_requests(_group(
            period_records,
            lambda r: r.project_key,
            lambda r: {"project_key": r.project_key, "project": r.project_name},
        )),
        # Per vendor carries the equivalent API cost.
        "by_vendor": _by_requests(_group(
            period_records,
            lambda r: r.vendor,
            lambda r: {"vendor": r.vendor},
            with_cost=True,
        )),
    }


def get_summary(period: str = "today", vendor: str = "all") -> dict:
    """Return a summary dict consumed by the Cld tab.

    ``period`` is one of ``today | week | month | all``.
    ``vendor`` is ``claude | codex | copilot | all`` or a
    dynamically-discovered AgentsView agent slug, e.g. ``gemini``.

    Keys returned:
      period     — echoed back
      vendor     — echoed back
      totals     — aggregate token counts for the requested period
      daily      — per-day list (last MAX_DAILY_DAYS days, newest first; all-time)
      by_model   — per-model-family breakdown for the requested period
      by_project — per-project breakdown for the requested period
      by_vendor  — per-vendor breakdown for the requested period
      recent_sessions — last _MAX_RECENT_SESSIONS sessions (all-time)
      per_entry_days — days whose stored Claude figures read high (all-time;
                  see ``code_usage_history``)
    """
    if period not in _VALID_PERIODS:
        period = "today"
    if not is_valid_vendor(vendor):
        vendor = "all"

    records = _summary_records(vendor)
    from src.usage import code_usage_history

    today = today_utc()
    since = period_since(period)

    def in_period(r: UsageRecord) -> bool:
        return since is None or r.ts.astimezone(timezone.utc).date() >= since

    period_records = [r for r in records if in_period(r)]

    # ---- totals for the requested period (with equivalent API cost) ----
    totals = _blank_counts(with_cost=True)
    for r in period_records:
        _add_record(totals, r, with_cost=True)

    # ---- daily buckets (always last MAX_DAILY_DAYS calendar days) ----
    daily_map = _group(
        records,
        lambda r: r.ts.astimezone(timezone.utc).date(),
        lambda r: {"date": r.ts.astimezone(timezone.utc).date().isoformat()},
    )
    sorted_days = sorted(daily_map.keys(), reverse=True)
    daily_list = [daily_map[d] for d in sorted_days[:MAX_DAILY_DAYS]]

    recent_sessions = _recent_sessions(records)

    time_series = build_time_series(records, period, today)
    prev_totals = build_prev_totals(records, period, today)

    result: dict = {
        "period": period,
        "vendor": vendor,
        "totals": totals,
        "daily": daily_list,
        **_breakdowns(period_records),
        "recent_sessions": recent_sessions,
        "bucket": bucket_unit(period),
        "time_series": time_series,
        "per_entry_days": (
            code_usage_history.per_entry_days() if vendor in ("all", "claude") else []
        ),
    }
    if prev_totals is not None:
        result["prev_totals"] = prev_totals
    return result


# ---------------------------------------------------------------------------
# Built-summary snapshots
# ---------------------------------------------------------------------------
#
# The mtime caches above make re-reading cheap, but a warm get_summary() still
# walks every live record (~745k on the hub PC, several passes), and a fresh
# process parses every transcript once. So no read waits for a build: it gets the
# last one with its age (docs/webapp/slow-reads.md in project-scaffolding), and
# the reply says ``unknown`` while a key has never been built.

_SUMMARY_MAX_AGE_S = 25.0  # a read past this starts a rebuild (< 30 s poll)
_SUMMARY_RETRY_S = 15.0    # least gap before a read retries a failed rebuild

_snapshots: Dict[Tuple[str, str], ReadSnapshot[dict]] = {}
_snapshots_lock = threading.Lock()
_prewarm_enabled = True


def _reset_summary_snapshots_for_tests() -> None:
    """Drop every built summary and keep the startup fill off."""
    global _prewarm_enabled
    with _snapshots_lock:
        _snapshots.clear()
        _prewarm_enabled = False


def _build(period: str, vendor: str) -> dict:
    started = time.monotonic()
    body = get_summary(period, vendor)
    _log.info(
        "ℹ️ code_usage: summary %s/%s built in %.2fs",
        period, vendor, time.monotonic() - started,
    )
    return body


def summary_snapshot(period: str = "today", vendor: str = "all") -> ReadSnapshot[dict]:
    """The held :func:`get_summary` of one ``(period, vendor)``.

    Callers must not mutate the value it returns: every reader shares it.
    """
    if period not in _VALID_PERIODS:
        period = "today"
    if not is_valid_vendor(vendor):
        vendor = "all"
    with _snapshots_lock:
        snapshot = _snapshots.get((period, vendor))
        if snapshot is None:
            snapshot = _snapshots[(period, vendor)] = ReadSnapshot(
                f"code_usage {period}/{vendor}",
                lambda: run_on(HEAVY_READ, _build, period, vendor),
                max_age_s=_SUMMARY_MAX_AGE_S,
                tick_s=_SUMMARY_RETRY_S,
            )
    return snapshot


async def prewarm_default_summary() -> None:
    """Build the key the Code tab opens with, so the first open after a restart
    finds a summary. A failure is logged and leaves the first read to retry."""
    if _prewarm_enabled:
        await summary_snapshot("today", "all").warm()
