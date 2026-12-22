"""Per-vendor $/Mtok pricing tables and per-record cost estimation.

Extracted out of ``code_usage.py`` — three independent pricing-table
loaders (Claude/OpenAI/Gemini) plus the cross-vendor cost dispatcher
(:func:`record_costs`) were one of five unrelated concerns that module mixed
together. ``code_usage.py`` imports :func:`record_costs` for its
``get_summary`` aggregation; nothing else here depends back on it.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Dict, Tuple

from src.usage.usage_common import UsageRecord, model_display

_log = logging.getLogger(__name__)

_PROJECT_ROOT: Path = Path(__file__).resolve().parents[2]

# Anthropic API list prices (USD per million tokens): per-version ``models``
# rates with a ``families`` fallback for family-only records (e.g. OTel deltas)
# or releases not yet listed. Loaded once from config/claude_pricing.json — the
# single source of truth. A missing or unreadable file logs a warning and prices
# at zero (unknown), which ``record_costs`` already treats as "no fabricated cost".
_PRICING_PATH: Path = _PROJECT_ROOT / "config" / "claude_pricing.json"

# Matches a Claude family + major(.minor) release token while rejecting 8-digit
# snapshot dates (e.g. ``claude-opus-4-20250514`` -> ``claude-opus-4``).
_CLAUDE_MODEL_RE = re.compile(
    r"\b(fable|opus|sonnet|haiku)[-\s](\d{1,2})(?!\d)(?:[-.](\d{1,2})(?!\d))?",
    re.IGNORECASE,
)

# OpenAI API list prices (USD per million tokens), keyed by display model id
# (what model_display returns for a Codex model, e.g. "GPT-5.5").  Used to
# show the equivalent metered-API cost of host-side Codex usage.  Loaded once
# from config/openai_pricing.json.  Codex's cached_input tokens are a *subset*
# of input (not additive), so the cost path prices the non-cached remainder at
# "input" and the cached portion at "cached_input".
_OPENAI_PRICING_PATH: Path = _PROJECT_ROOT / "config" / "openai_pricing.json"

# Gemini API list prices in USD per million tokens, keyed by family (what
# gemini_family collapses an AGY model name to).  Used to show the
# equivalent metered-API cost of AGY/Antigravity usage — an estimate
# against Google list prices, same idea as Codex vs OpenAI.  AGY cache reads
# are reported separately/additively (Claude-style), priced at "cache_read".
_GEMINI_PRICING_PATH: Path = _PROJECT_ROOT / "config" / "gemini_pricing.json"

# Memoized price tables, keyed by cache slot ("claude" / "openai" / "gemini");
# populated lazily by ``_load_priced_table``.
_priced_table_cache: Dict[str, Dict[str, Dict[str, float]]] = {}


def _load_priced_table(
    path: Path,
    top_key: str,
    cache_slot: str,
) -> Dict[str, Dict[str, float]]:
    """Return a per-family/per-model price table, loaded once from config and cached.

    Shared loader for the Claude/OpenAI/Gemini pricing tables, which differ
    only in the config path, the JSON top-level key, and which cache slot to
    memoize into.
    When ``path`` is missing or malformed the table is empty (a warning is
    logged): every model then prices at zero rather than at a stale copy of
    the rates, so the cost display never hard-fails and never lies.
    """
    cached = _priced_table_cache.get(cache_slot)
    if cached is not None:
        return cached

    pricing: Dict[str, Dict[str, float]] = {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        table = raw.get(top_key) or {}
        if isinstance(table, dict) and table:
            pricing = {
                name: {k: float(v) for k, v in rates.items()}
                for name, rates in table.items()
                if isinstance(rates, dict)
            }
    except (OSError, ValueError, TypeError) as exc:
        _log.warning(
            "⚠️ usage_pricing: pricing unavailable, costs read as zero (%s unreadable): %s",
            path, exc,
        )
    _priced_table_cache[cache_slot] = pricing
    return pricing


def claude_model_key(model: str) -> str:
    """Normalize a Claude model id to its canonical version key, or "" if none.

    Strips dated snapshot suffixes (``-20251001``), context qualifiers
    (``[1m]``), provider prefixes and dot/space separators so every form of a
    release maps to its key in ``config/claude_pricing.json`` (e.g.
    ``claude-haiku-4-5-20251001`` -> ``claude-haiku-4-5``).  Family-only names
    such as ``Opus`` return ``""`` so callers fall back to the family table.
    """
    m = _CLAUDE_MODEL_RE.search(model)
    if not m:
        return ""
    family, major, minor = m.group(1).lower(), m.group(2), m.group(3)
    return f"claude-{family}-{major}-{minor}" if minor else f"claude-{family}-{major}"


def load_pricing() -> Dict[str, Dict[str, float]]:
    """Return the per-family Claude fallback price table, loaded once and cached."""
    return _load_priced_table(_PRICING_PATH, "families", "claude")


def load_claude_model_pricing() -> Dict[str, Dict[str, float]]:
    """Return the per-version Claude price table, loaded once and cached."""
    return _load_priced_table(_PRICING_PATH, "models", "claude_models")


def load_openai_pricing() -> Dict[str, Dict[str, float]]:
    """Return the per-model OpenAI price table, loaded once and cached."""
    return _load_priced_table(_OPENAI_PRICING_PATH, "models", "openai")


def gemini_family(model: str) -> str:
    """Collapse an AGY model name to a Gemini pricing family.

    AgentsView surfaces both raw ids (``gemini-3.1-pro-preview``) and
    display names (``Gemini 3.1 Pro (High)``) — family matching by
    substring covers both.  Unknown names return "" (prices at zero, no
    fabricated cost).
    """
    m = model.lower().replace(" ", "-")
    if "gemini" not in m:
        return ""
    if "flash-lite" in m:
        return "flash-lite"
    if "flash" in m:
        return "flash"
    if "pro" in m:
        return "pro"
    return ""


def load_gemini_pricing() -> Dict[str, Dict[str, float]]:
    """Return the per-family Gemini price table, loaded once and cached."""
    return _load_priced_table(_GEMINI_PRICING_PATH, "families", "gemini")


def record_costs(r: "UsageRecord") -> Tuple[float, float, float]:
    """Return ``(input_cost, output_cost, cache_read_cost)`` in USD for one record.

    Priced against the record's own model, so a mixed-model / mixed-vendor
    period is summed correctly.  Unknown models price at zero (no fabricated
    cost).  The cost maps into the same three tiles the SPA shows.

    Claude: matched against per-version rates in ``config/claude_pricing.json``
    (``models``) first so history on older releases keeps its real rates,
    falling back to the current family row (``families``) for family-only
    records or newer releases not yet listed.  Input-tile cost folds in
    cache-creation tokens (5-min cache-write rate) to mirror the tile
    (``input + cache_creation``).  Haiku 5.5's >100K long-context tier is not
    modelled (rolled-up history does not retain per-request prompt length).

    Codex: ``cached_input`` tokens are a *subset* of ``input_tokens``, so the
    non-cached remainder is priced at the input rate and the cached portion at
    the (cheaper) cached_input rate — no double counting.  Reasoning tokens are
    already inside ``output_tokens`` and bill at the output rate.  The >272K
    long-context surcharge (2x input / 1.5x output) is not modelled — this is an
    estimate, and per-request context size isn't tracked.

    AGY: priced per tile against Gemini API list prices
    (``config/gemini_pricing.json``), same estimate-vs-list-prices idea as
    Codex — AgentsView's own ``cost_usd`` is unreliable here (it can't price
    the display-name model ids ``antigravity-cli`` sessions carry).  Cache
    reads are reported separately/additively (Claude-style), priced at the
    implicit-caching rate.

    Copilot and any other AgentsView-sourced vendor: ``credits_usd`` carries
    the record's own dollar figure — Copilot's *exact* billed AI Credits —
    returned directly as the input-cost slot so it still nets into
    the same three-tile total the SPA sums, never re-priced against a hub
    rate table.  This must be checked before the Claude family-substring
    fallback below, or a Copilot call that resolved to e.g.
    ``claude-sonnet-4.5`` would get silently re-priced at the Anthropic
    subscription rate instead of its own credit charge.
    """
    if r.vendor == "agy":
        rates = load_gemini_pricing().get(gemini_family(r.model))
        if not rates:
            return 0.0, 0.0, 0.0
        input_cost = r.input_tokens * rates.get("input", 0.0) / 1_000_000
        output_cost = r.output_tokens * rates.get("output", 0.0) / 1_000_000
        cache_read_cost = (
            r.cache_read_tokens * rates.get("cache_read", 0.0) / 1_000_000
        )
        return input_cost, output_cost, cache_read_cost

    if r.vendor not in ("claude", "codex"):
        return r.credits_usd, 0.0, 0.0

    if r.vendor == "codex":
        rates = load_openai_pricing().get(model_display(r.model))
        if not rates:
            return 0.0, 0.0, 0.0
        non_cached_input = max(r.input_tokens - r.cache_read_tokens, 0)
        input_cost = non_cached_input * rates.get("input", 0.0) / 1_000_000
        output_cost = r.output_tokens * rates.get("output", 0.0) / 1_000_000
        cache_read_cost = (
            r.cache_read_tokens * rates.get("cached_input", 0.0) / 1_000_000
        )
        return input_cost, output_cost, cache_read_cost

    key = claude_model_key(r.model)
    rates = (
        load_claude_model_pricing().get(key) if key else None
    ) or load_pricing().get(model_display(r.model))
    if not rates:
        return 0.0, 0.0, 0.0
    input_cost = (
        r.input_tokens * rates.get("input", 0.0)
        + r.cache_creation_tokens * rates.get("cache_write", 0.0)
    ) / 1_000_000
    output_cost = r.output_tokens * rates.get("output", 0.0) / 1_000_000
    cache_read_cost = r.cache_read_tokens * rates.get("cache_read", 0.0) / 1_000_000
    return input_cost, output_cost, cache_read_cost
