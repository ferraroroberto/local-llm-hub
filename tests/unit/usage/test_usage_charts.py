"""Trend-chart bucketing: Day draws daily bars, Week weekly, Month and All
monthly, with a fixed number of bars for each."""

from __future__ import annotations

from datetime import date, datetime, timezone

from src.usage import usage_charts, usage_common

TODAY = date(2026, 10, 12)  # a Monday


def _r(day: date, model: str = "claude-sonnet-5", requests: int = 1) -> usage_common.UsageRecord:
    return usage_common.UsageRecord(
        session_id="s", project_key="k", project_name="k", model=model,
        ts=datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc),
        input_tokens=10, output_tokens=5, cache_creation_tokens=2,
        cache_read_tokens=3, requests=requests,
    )


def _labels(series: list) -> list:
    return [b["label"] for b in series]


def test_each_period_draws_its_own_bar_size_and_count():
    for period, unit, count, first, last in (
        ("today", "day", 14, "Sep 29", "Oct 12"),
        ("week", "week", 12, "Jul 27", "Oct 12"),
        ("month", "month", 12, "Nov 2025", "Oct 2026"),
        ("all", "month", 12, "Nov 2025", "Oct 2026"),
    ):
        series = usage_charts.build_time_series([_r(TODAY)], period, TODAY)
        assert usage_charts.bucket_unit(period) == unit, period
        assert len(series) == count, period
        assert (series[0]["label"], series[-1]["label"]) == (first, last), period


def test_week_bars_run_monday_to_sunday():
    series = usage_charts.build_time_series(
        [_r(date(2026, 10, 5)), _r(date(2026, 10, 11)), _r(TODAY, "gpt-5.5"), _r(date(2026, 7, 26))],
        "week", TODAY,
    )
    by_label = {b["label"]: b["models"] for b in series}
    assert by_label["Oct 5"]["Sonnet"] == {
        "input_tokens": 24, "output_tokens": 10, "cache_read_tokens": 6, "requests": 2,
    }
    assert list(by_label["Oct 12"]) == ["GPT-5.5"]
    assert sum(len(m) for m in by_label.values()) == 2  # Jul 26 is before the first bar


def test_month_bars_hold_their_calendar_month():
    series = usage_charts.build_time_series(
        [_r(date(2025, 10, 31)), _r(date(2025, 11, 1)), _r(date(2026, 9, 30)), _r(TODAY, requests=4)],
        "month", TODAY,
    )
    assert series[0]["models"]["Sonnet"]["requests"] == 1
    assert series[-2]["models"]["Sonnet"]["requests"] == 1
    assert series[-1]["models"]["Sonnet"]["requests"] == 4


def test_all_is_empty_without_records():
    assert usage_charts.build_time_series([], "all", TODAY) == []
