"""Time-series bucketing and period-over-period comparison for the Cld tab.

Extracted out of ``code_usage.py`` — chart bucketing (weekly/monthly
rollups, the previous-period comparison) was one of five unrelated concerns
that module mixed together. ``code_usage.py`` imports :func:`build_time_series`
and :func:`build_prev_totals` for its ``get_summary`` aggregation; nothing
here depends back on it.
"""

from __future__ import annotations

from datetime import date, timedelta, timezone
from typing import Callable, Dict, List, Optional, Tuple

from src.usage.usage_common import UsageRecord, model_display

# How many days of daily history to return (also bounds code_usage.get_summary's
# plain "daily" list, not just the "today"-period chart buckets here).
MAX_DAILY_DAYS = 14

# The bar size of each period and how many bars each size draws: the rule of
# github-copilot-usage, so both apps read the same way.
_UNITS = {"today": "day", "week": "week", "month": "month", "all": "month"}
_BARS = {"day": MAX_DAILY_DAYS, "week": 12, "month": 12}


def _week_start(d: date) -> date:
    """Return the Monday of the ISO week containing d."""
    return d - timedelta(days=d.weekday())


def _month_start(d: date) -> date:
    return date(d.year, d.month, 1)


def _months_back(d: date, months: int) -> date:
    """The first day of the month ``months`` before the one holding ``d``."""
    year, month = divmod(d.year * 12 + d.month - 1 - months, 12)
    return date(year, month + 1, 1)


_BUCKET_OF: Dict[str, Callable[[date], date]] = {
    "day": lambda d: d, "week": _week_start, "month": _month_start,
}
_START_BACK: Dict[str, Callable[[date, int], date]] = {
    "day": lambda today, i: today - timedelta(days=i),
    "week": lambda today, i: _week_start(today) - timedelta(weeks=i),
    "month": _months_back,
}


def bucket_unit(period: str) -> str:
    """``day``, ``week`` or ``month``: what one bar covers in this period."""
    return _UNITS.get(period, "day")


def bucket_plan(
    period: str, today: date, first: Optional[date]
) -> Tuple[str, List[date], Callable[[date], date]]:
    """The chart buckets of a period: ``(unit, oldest-first bucket starts, day -> its bucket)``.

    Day draws 14 daily bars, Week 12 weekly bars, Month and All 12 monthly
    bars, each ending with the bucket that holds ``today``. All has no buckets
    when ``first`` (the earliest recorded day) is None.
    """
    unit = bucket_unit(period)
    if period == "all" and first is None:
        return unit, [], _BUCKET_OF[unit]
    starts = [_START_BACK[unit](today, i) for i in range(_BARS[unit] - 1, -1, -1)]
    return unit, starts, _BUCKET_OF[unit]


def bucket_label(unit: str, start: date) -> str:
    return start.strftime("%b %Y") if unit == "month" else start.strftime("%b ") + str(start.day)


def build_time_series(
    records: List[UsageRecord], period: str, today: date
) -> list:
    """Build oldest-first time-series buckets with per-model breakdown for the chart.

    The buckets are :func:`bucket_plan`'s. Each bucket: ``{"label": str, "models": {family: {input_tokens, output_tokens, requests}}}``.
    ``input_tokens`` already folds in ``cache_creation_tokens`` so the chart shows billed in.
    """
    def day_of(r: UsageRecord) -> date:
        return r.ts.astimezone(timezone.utc).date()

    first = min((day_of(r) for r in records), default=None) if period == "all" else None
    unit, buckets, to_bucket = bucket_plan(period, today, first)
    bmap: Dict[date, Dict[str, dict]] = {b: {} for b in buckets}

    for r in records:
        bk = to_bucket(day_of(r))
        if bk not in bmap:
            continue
        family = model_display(r.model)
        if family not in bmap[bk]:
            bmap[bk][family] = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "requests": 0}
        slot = bmap[bk][family]
        slot["input_tokens"] += r.input_tokens + r.cache_creation_tokens
        slot["output_tokens"] += r.output_tokens
        slot["cache_read_tokens"] += r.cache_read_tokens
        # ``requests`` is an aggregation weight, not a flag (see UsageRecord):
        # a code_usage_history synthetic rollup row carries the N calls it
        # summarises, and an OTel-derived record carries 0. Counting 1 per row
        # undercounted every pruned day and overcounted every OTel delta.
        slot["requests"] += r.requests

    result = []
    for b in buckets:
        result.append({"label": bucket_label(unit, b), "models": bmap[b]})
    return result


def build_prev_totals(
    records: List[UsageRecord], period: str, today: date
) -> Optional[dict]:
    """Return aggregate counts for the period immediately preceding the current window.

    today  → yesterday
    week   → 7 days ending last Sunday (today−13 .. today−7)
    month  → 30-day window ending 30 days ago (today−59 .. today−30)
    all    → None (omitted from response)

    For a non-"all" period the dict is always returned (zero-filled when the
    preceding window had no activity), so the SPA can show a "new" badge for a
    metric whose prior value was 0 instead of hiding the comparison entirely —
    e.g. a vendor like Codex that has no data in the previous week.
    """
    if period == "all":
        return None

    if period == "today":
        lo = hi = today - timedelta(days=1)
    elif period == "week":
        lo, hi = today - timedelta(days=13), today - timedelta(days=7)
    else:  # month
        lo, hi = today - timedelta(days=59), today - timedelta(days=30)

    acc = {
        "input_tokens": 0, "output_tokens": 0,
        "cache_creation_tokens": 0, "cache_read_tokens": 0, "requests": 0,
    }
    for r in records:
        d = r.ts.astimezone(timezone.utc).date()
        if lo <= d <= hi:
            acc["input_tokens"] += r.input_tokens
            acc["output_tokens"] += r.output_tokens
            acc["cache_creation_tokens"] += r.cache_creation_tokens
            acc["cache_read_tokens"] += r.cache_read_tokens
            # Weight, not a flag — same reason as build_time_series.
            # The "month" window (days 30-59 back) is always entirely past
            # Claude Code's ~30-day transcript retention, so it is sourced
            # from synthetic rollup rows alone and undercounted by 1-per-row.
            acc["requests"] += r.requests
    return acc
