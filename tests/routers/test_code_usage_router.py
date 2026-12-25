"""Unit tests for app_web/routers/code_usage.py (issue #280).

Mirrors ``test_telemetry_router.py``: through the parent hub's FastAPI app via
TestClient.  With ``AGENTSVIEW_BASE_URL=""`` (conftest) the summary must carry
a disabled/unreachable ``agentsview`` block without raising — the Code-tab
mirror of the Telemetry tab's ``langfuse_reachable`` contract.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from src import server as server_mod
from src.usage import agentsview_usage as av
from src.usage import claude_code_otel, code_usage, codex_usage, copilot_usage
from src.usage.usage_common import UsageRecord


def _client() -> TestClient:
    return TestClient(server_mod.app)


def _built(period: str = "today", vendor: str = "all") -> None:
    """Build the summary first: the route never waits for a build."""
    asyncio.run(code_usage.summary_snapshot(period, vendor).warm())


def _record(vendor: str) -> UsageRecord:
    return UsageRecord(
        session_id=f"{vendor}-s1",
        project_key="E--automation-demo",
        project_name="demo",
        model="claude-fable-5",
        ts=datetime.now(timezone.utc),
        input_tokens=100,
        output_tokens=50,
        cache_creation_tokens=0,
        cache_read_tokens=10,
        vendor=vendor,
    )


@pytest.fixture
def one_record_per_vendor(monkeypatch):
    """Every vendor source yields one record dated now, hermetically.

    Replaces the dev machine's real transcripts (a ~20s cold scan) with a
    known set, so the vendor filter below is checked against rows that are
    actually there rather than an empty summary that passes vacuously.
    """
    monkeypatch.setattr(code_usage, "_claude_records", lambda: [_record("claude")])
    monkeypatch.setattr(codex_usage, "all_records", lambda: [_record("codex")])
    monkeypatch.setattr(copilot_usage, "all_records", lambda: [_record("copilot")])
    monkeypatch.setattr(av, "all_records", lambda: [_record("agy")])
    monkeypatch.setattr(
        claude_code_otel, "get_usage_summary",
        lambda period="all": {"rows": [], "totals": {}, "period": period, "source": "otel"},
    )


def test_summary_shape_for_every_period(one_record_per_vendor):
    """Moved from the e2e suite (#599): every valid period answers 200 with
    the keys the Code tab reads, including the equivalent-API-cost totals
    (#52)."""
    for period in ("today", "week", "month", "all"):
        _built(period)
        r = _client().get("/admin/api/code/usage/summary", params={"period": period})
        assert r.status_code == 200, f"period={period}: {r.text}"
        body = r.json()
        for key in ("period", "vendor", "totals", "daily", "by_model", "by_project",
                    "by_vendor", "recent_sessions"):
            assert key in body, f"period={period}: missing key {key!r}"
        assert body["period"] == period
        assert isinstance(body["totals"], dict)
        for cost_key in ("input_cost", "output_cost", "cache_read_cost"):
            assert cost_key in body["totals"], f"period={period}: missing {cost_key!r}"
            assert isinstance(body["totals"][cost_key], (int, float))
        for key in ("daily", "by_model", "by_project", "by_vendor", "recent_sessions"):
            assert isinstance(body[key], list), f"period={period}: {key} not a list"


def test_vendor_param_scopes_by_vendor_rows(one_record_per_vendor):
    """Moved from the e2e suite (#599): each vendor is echoed back and its
    ``by_vendor`` rows carry only that vendor (#71, #231); ``all`` carries
    every native vendor plus the curated agy one (#280)."""
    expected = {
        "all": {"claude", "codex", "copilot", "agy"},
        "claude": {"claude"},
        "codex": {"codex"},
        "copilot": {"copilot"},
    }
    for vendor, want in expected.items():
        _built("all", vendor)
        r = _client().get(
            "/admin/api/code/usage/summary", params={"period": "all", "vendor": vendor},
        )
        assert r.status_code == 200, f"vendor={vendor}: {r.text}"
        body = r.json()
        assert body["vendor"] == vendor
        assert {row["vendor"] for row in body["by_vendor"]} == want, f"vendor={vendor}"


def test_summary_carries_agentsview_block():
    av._reset_for_tests()  # defensive: the snapshot is a module singleton
    r = _client().get("/admin/api/code/usage/summary?period=today&vendor=all")
    assert r.status_code == 200, r.text
    body = r.json()
    block = body.get("agentsview")
    assert block is not None, body.keys()
    for key in ("enabled", "reachable", "vendors", "error", "version"):
        assert key in block, block
    # conftest disables the integration: no probe, not reachable.
    assert block["enabled"] is False
    assert block["reachable"] is False
    assert block["vendors"] == []


def test_unknown_vendor_coerces_to_all():
    r = _client().get("/admin/api/code/usage/summary?vendor=bogus")
    assert r.status_code == 200, r.text
    assert r.json()["vendor"] == "all"


def test_summary_parse_runs_off_the_event_loop(monkeypatch):
    """#559: ``get_summary`` parses session JSONL off disk. Run inline in the
    ``async def`` route it stalls the one loop that also serves every
    ``/v1/*`` request in this process, so it must run in a worker thread."""
    seen = {}

    def fake_get_summary(period, vendor):
        try:
            asyncio.get_running_loop()
            seen["on_loop"] = True
        except RuntimeError:
            seen["on_loop"] = False
        return {"period": period, "vendor": vendor}

    monkeypatch.setattr(code_usage, "get_summary", fake_get_summary)
    _built()
    r = _client().get("/admin/api/code/usage/summary")
    assert r.status_code == 200, r.text
    assert seen == {"on_loop": False}


def test_a_never_built_summary_answers_unknown_without_figures(one_record_per_vendor):
    r = _client().get("/admin/api/code/usage/summary")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reading"]["state"] == "unknown"
    assert body["reading"]["age_seconds"] is None
    assert "totals" not in body


def test_a_built_summary_carries_its_age(one_record_per_vendor):
    _built()
    reading = _client().get("/admin/api/code/usage/summary").json()["reading"]
    assert reading["state"] == "current"
    assert reading["age_seconds"] >= 0


def test_failed_summary_is_not_a_zero_usage_day(monkeypatch):
    """#580: a summary that could not be built must answer as a failure, never
    as a 200 whose empty totals read like an idle day.

    The old shape returned 200 with zeroed ``totals``/``by_*`` plus an
    ``error`` field the client never read, so a broken load drew the same
    empty chart as a genuinely zero-usage period — the fleet's recurring
    defect of folding "could not determine" into the passing state."""

    def boom(period, vendor):
        raise RuntimeError("transcript store unreadable")

    monkeypatch.setattr(code_usage, "get_summary", boom)
    _built()
    r = _client().get("/admin/api/code/usage/summary?period=today&vendor=all")

    assert r.status_code == 503, r.text
    body = r.json()
    # The failure's type reaches the surface; its message stays in the hub log,
    # since it can hold a path or a host.
    assert body["error"] == "RuntimeError"
    assert "RuntimeError" in body["detail"]
    assert "transcript store unreadable" not in r.text
    # Crucially: no zero-shaped payload for a caller to mistake for data.
    for key in ("totals", "daily", "by_model", "by_project", "by_vendor",
                "recent_sessions"):
        assert key not in body, f"{key} present on a failed summary: {body}"


def test_zero_usage_day_still_renders_as_data(monkeypatch):
    """The flip side of #580: an honestly empty period is a *successful*
    summary and must keep its 200 with real (zero) totals — the error state
    is driven by the server reporting failure, never inferred from zeroes."""

    def empty(period, vendor):
        return {
            "period": period, "vendor": vendor,
            "totals": {"requests": 0, "input_tokens": 0, "output_tokens": 0},
            "by_model": [], "by_project": [], "by_vendor": [],
            "recent_sessions": [],
        }

    monkeypatch.setattr(code_usage, "get_summary", empty)
    _built()
    r = _client().get("/admin/api/code/usage/summary?period=today&vendor=all")

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["totals"] == {"requests": 0, "input_tokens": 0, "output_tokens": 0}
    assert "error" not in body


def test_discovered_vendor_accepted(monkeypatch):
    av._reset_for_tests()
    snap = av._Snapshot(vendors=["gemini"], reachable=True)
    monkeypatch.setattr(av, "_snapshot", snap)

    r = _client().get("/admin/api/code/usage/summary?vendor=gemini")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["vendor"] == "gemini"
    assert body["agentsview"]["vendors"] == ["gemini"]

    av._reset_for_tests()


def test_history_endpoint_serves_the_cache_and_never_zeroes_unknown(monkeypatch):
    """The history endpoint answers from the cache: an uncomputed cache is
    ``empty`` with ``unknown`` cells and a Grok ``not_measured``, never 0."""
    r = _client().get(
        "/admin/api/code/usage/history", params={"from": "2026-06-08", "to": "2026-06-09"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["cache"]["state"] == "empty"
    assert [d["date"] for d in body["days"]] == ["2026-06-08", "2026-06-09"]
    cells = body["days"][0]["vendors"]
    assert cells["claude"] == {"state": "unknown"}
    assert cells["grok"] == {"state": "not_measured"}


def test_history_refresh_param_starts_a_recalculation_without_waiting(monkeypatch):
    from src.usage import token_history

    calls = []
    monkeypatch.setattr(token_history, "request_refresh", lambda: calls.append(1) or True)

    r = _client().get("/admin/api/code/usage/history?refresh=true")

    assert r.status_code == 200, r.text
    assert calls  # started; the answer is still the (empty) cache
    assert r.json()["cache"]["state"] == "empty"


@pytest.mark.parametrize("query", ["from=2026-06-10&to=2026-06-01", "from=garbage"])
def test_history_rejects_a_bad_range(query):
    r = _client().get(f"/admin/api/code/usage/history?{query}")
    assert r.status_code == 422, r.text
    assert r.json()["detail"]
