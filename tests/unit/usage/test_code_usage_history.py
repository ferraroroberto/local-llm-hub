"""Unit tests for src/usage/code_usage_history.py (#280 follow-up).

The conftest autouse fixture points the snapshot at a per-test temp file;
these tests exercise the max-merge write path, the per-vendor cutoff read
path, and the requests-weight flow through get_summary.
"""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from src.usage import code_usage
from src.usage import code_usage_history as hist
from src.usage.sessions.turns import SessionBuilder
from src.usage.usage_common import UsageRecord
from src.usage.usage_pricing import record_costs


def _rec(day: str, vendor: str = "claude", model: str = "claude-sonnet-5",
         out: int = 100, sid: str = "s1") -> UsageRecord:
    return UsageRecord(
        session_id=sid,
        project_key="E--automation-demo",
        project_name="demo",
        model=model,
        ts=datetime.fromisoformat(day + "T10:00:00+00:00"),
        input_tokens=10,
        output_tokens=out,
        cache_creation_tokens=0,
        cache_read_tokens=5,
        vendor=vendor,
    )


def test_max_merge_and_cutoff_no_double_count():
    live = [_rec("2026-07-01"), _rec("2026-07-01", sid="s2"), _rec("2026-07-10")]
    hist.update_from_records(live)

    # While the day is still live, no synthetic record duplicates it.
    assert hist.synthetic_records(live, "all") == []

    # Files for 2026-07-01 get pruned: only that day comes back, with the
    # rolled-up requests weight and summed tokens.
    pruned = [_rec("2026-07-10")]
    hist.update_from_records(pruned)  # shrunken view must not shrink history
    synth = hist.synthetic_records(pruned, "all")
    assert len(synth) == 1
    s = synth[0]
    assert s.ts.date().isoformat() == "2026-07-01"
    assert s.requests == 2
    assert s.output_tokens == 200
    assert s.vendor == "claude"


def test_vendor_scoping_and_absent_vendor():
    hist.update_from_records([_rec("2026-07-01"), _rec("2026-07-02", vendor="agy", model="gemini-3-pro")])
    # agy has no live records at all -> all its history applies.
    synth = hist.synthetic_records([_rec("2026-07-05")], "agy")
    assert [r.vendor for r in synth] == ["agy"]
    # Vendor filter excludes other vendors' history.
    assert all(r.vendor == "claude" for r in hist.synthetic_records([], "claude"))


def test_requests_weight_flows_through_summary(monkeypatch):
    # No live records at all: summary is fed purely by synthetic history.
    hist.update_from_records([_rec("2026-06-01"), _rec("2026-06-01", sid="s2")])
    monkeypatch.setattr(code_usage, "_gather_records", lambda vendor="all": [])
    summary = code_usage.get_summary("all", "claude")
    assert summary["totals"]["requests"] == 2
    assert summary["totals"]["output_tokens"] == 200


def test_corrupt_file_starts_fresh(tmp_path):
    p = tmp_path / "hist.json"
    p.write_text("{not json", encoding="utf-8")
    hist._reset_for_tests(p)
    hist.update_from_records([_rec("2026-07-01")])  # must not raise
    assert len(hist.synthetic_records([], "all")) == 1


def test_persists_across_reload(tmp_path):
    p = tmp_path / "hist.json"
    hist._reset_for_tests(p)
    hist.update_from_records([_rec("2026-07-01")])
    with hist._lock:
        hist._save_locked()
    hist._reset_for_tests(p)  # simulate hub restart
    synth = hist.synthetic_records([], "all")
    assert len(synth) == 1
    assert synth[0].output_tokens == 100


def _entry(msg_id, out, day="2026-07-01", second=0):
    message = {"model": "claude-sonnet-5", "usage": {
        "input_tokens": 10, "output_tokens": out,
        "cache_creation_input_tokens": 3, "cache_read_input_tokens": 5,
    }}
    if msg_id:
        message["id"] = msg_id
    return {"type": "assistant", "timestamp": f"{day}T10:00:{second:02d}Z",
            "sessionId": "s1", "message": message}


def _transcript(tmp_path, entries):
    path = tmp_path / "E--automation-demo" / "s1.jsonl"
    path.parent.mkdir(exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    return path


def test_a_call_written_as_several_entries_counts_once(tmp_path):
    """Output grows while a reply streams, so the call's last entry is the true one."""
    path = _transcript(tmp_path, [
        _entry("m1", 2), _entry("m1", 2, second=1), _entry("m1", 90, second=2),
        _entry(None, 7, second=3), _entry(None, 7, second=4),
    ])
    turns = SessionBuilder()
    records = code_usage._parse_jsonl_file(path, "E--automation-demo", turns)

    assert sum(r.requests for r in records) == 3
    assert sum(r.input_tokens for r in records) == 30
    assert sum(r.output_tokens for r in records) == 104
    [session] = turns.finish()
    [turn] = session.turns
    assert (turn.calls, turn.output_tokens) == (3, 104)
    assert turn.cost == pytest.approx(sum(sum(record_costs(r)) for r in records))


def test_history_is_rebuilt_once_where_the_transcripts_still_cover_it(tmp_path):
    stored = tmp_path / "hist.json"

    def _old(day, entries):
        return {"date": day, "vendor": "claude", "model": "claude-sonnet-5",
                "project_key": "E--automation-demo", "project_name": "demo",
                "requests": entries, "input_tokens": 10 * entries,
                "output_tokens": 92 * (entries // 2), "cache_creation_tokens": 3 * entries,
                "cache_read_tokens": 5 * entries, "reasoning_output_tokens": 0,
                "credits_usd": 0.0}

    # 07-01: both entries are still on disk. 07-02: two of its four were pruned.
    rows = {f"{e['date']}|claude|claude-sonnet-5|E--automation-demo": e
            for e in (_old("2026-07-01", 2), _old("2026-07-02", 4))}
    original = json.dumps({"entries": rows})
    stored.write_text(original, encoding="utf-8")
    hist._reset_for_tests(stored)
    # m0 straddles midnight: its second entry is what 06-30 does not hold.
    rows["2026-06-30|claude|claude-sonnet-5|E--automation-demo"] = _old("2026-06-30", 2)
    original = json.dumps({"entries": rows})
    stored.write_text(original, encoding="utf-8")
    path = _transcript(tmp_path, [
        _entry("m0", 92, day="2026-06-29"), _entry("m0", 92, day="2026-06-30"),
        _entry("m9", 92, day="2026-06-30"),
        _entry("m1", 2), _entry("m1", 90),
        _entry("m2", 2, day="2026-07-02"), _entry("m2", 90, day="2026-07-02"),
    ])

    hist.update_from_records(code_usage._parse_jsonl_file(path, "E--automation-demo"))
    hist._reset_for_tests(stored)  # a restart must neither redo nor forget it

    by_day = {r.ts.date().isoformat(): r for r in hist.synthetic_records([], "claude")}
    assert (by_day["2026-06-30"].requests, by_day["2026-06-30"].output_tokens) == (1, 92)
    assert (by_day["2026-07-01"].requests, by_day["2026-07-01"].output_tokens) == (1, 90)
    assert (by_day["2026-07-02"].requests, by_day["2026-07-02"].output_tokens) == (4, 184)
    assert hist.per_entry_days() == ["2026-07-02"]
    assert (tmp_path / "hist.per-entry.json").read_text(encoding="utf-8") == original
