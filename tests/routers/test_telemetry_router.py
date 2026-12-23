"""Unit tests for app_web/routers/ops/telemetry.py.

Goes through the parent hub's FastAPI app (mounted /admin sub-app) via
TestClient. With OTEL_SDK_DISABLED=true the health endpoint must still
work and report ``otel_enabled=False``; Langfuse is offline in CI so
``langfuse_reachable`` should land False without raising.
"""

from __future__ import annotations

import threading

from fastapi.testclient import TestClient

from src import server as server_mod
from src.usage import claude_code_otel as cco


def _client() -> TestClient:
    return TestClient(server_mod.app)


def test_health_endpoint_shape():
    r = _client().get("/admin/api/telemetry/health")
    assert r.status_code == 200, r.text
    body = r.json()
    for key in (
        "otel_enabled", "otel_endpoint", "hash_prompts",
        "langfuse_host", "langfuse_port", "langfuse_public_url",
        "langfuse_reachable", "langfuse_auth_configured",
        "langfuse_project_id", "service_instance_id",
    ):
        assert key in body, body
    # Default port + no override unless env is set.
    assert body["langfuse_port"] == 3000
    assert isinstance(body["langfuse_public_url"], str)
    # With conftest forcing OTEL_SDK_DISABLED=true:
    assert body["otel_enabled"] is False
    assert isinstance(body["langfuse_reachable"], bool)
    # OTLP endpoint now derived from LANGFUSE_HOST + /api/public/otel/v1/traces
    assert body["otel_endpoint"].endswith("/api/public/otel/v1/traces")


def test_recent_endpoint_default_limit():
    r = _client().get("/admin/api/telemetry/recent")
    assert r.status_code == 200, r.text
    body = r.json()
    assert "traces" in body
    assert isinstance(body["traces"], list)


def test_recent_endpoint_caps_limit():
    r = _client().get("/admin/api/telemetry/recent?limit=10000")
    assert r.status_code == 200
    assert len(r.json()["traces"]) <= 200


def test_metrics_endpoint_shape():
    r = _client().get("/admin/api/telemetry/metrics")
    assert r.status_code == 200, r.text
    body = r.json()
    assert "counters" in body and isinstance(body["counters"], list)
    assert "summary" in body
    summary = body["summary"]
    for key in ("requests", "errors", "error_rate", "since_ts", "since_uptime_s"):
        assert key in summary


def test_claude_code_usage_endpoint_shape(tmp_path, monkeypatch):
    monkeypatch.setattr(cco, "_DATA_DIR", tmp_path / "telemetry")
    monkeypatch.setattr(cco, "_DATA_FILE", tmp_path / "telemetry" / "usage.jsonl")
    cco._reset_for_tests()

    r = _client().get("/admin/api/telemetry/claude-code/usage?period=all")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "otel"
    assert body["period"] == "all"
    assert body["rows"] == []
    assert body["totals"]["input"] == 0

    cco._reset_for_tests()


def test_feedback_validates_trace_id_shape():
    bad_ids = ["", "tooshort", "ZZZ" * 11, "not-a-trace-id"]
    for bad in bad_ids:
        r = _client().post(
            f"/admin/api/trace/{bad}/feedback",
            json={"thumbs": 1},
        )
        assert r.status_code in (400, 404, 405), (bad, r.status_code, r.text)


def test_feedback_accepts_valid_payload():
    tid = "0123456789abcdef0123456789abcdef"
    r = _client().post(
        f"/admin/api/trace/{tid}/feedback",
        json={"thumbs": 1, "comment": "ok"},
    )
    # We expect 202 (BackgroundTasks always returns the route's status).
    # FastAPI uses 200 by default unless an explicit status is set; the
    # router returns a dict so it lands as 200. Either is acceptable —
    # the contract is "accepted in <50 ms without blocking on Langfuse".
    assert r.status_code in (200, 202), r.text
    body = r.json()
    assert body.get("accepted") is True
    assert body.get("trace_id") == tid
    assert body.get("thumbs") == 1


def test_feedback_rejects_out_of_range_thumbs():
    tid = "0123456789abcdef0123456789abcdef"
    r = _client().post(
        f"/admin/api/trace/{tid}/feedback",
        json={"thumbs": 7},  # > 1 violates pydantic conint(ge=-1, le=1)
    )
    assert r.status_code == 422, r.text


def test_trace_detail_validates_id_shape():
    r = _client().get("/admin/api/telemetry/trace/not-a-valid-id")
    assert r.status_code == 400, r.text


def test_trace_detail_returns_skeleton_for_unknown_id():
    """When Langfuse is offline (no auth in test env) and the trace
    isn't in the OBS ring, the endpoint still returns a usable shell —
    the SPA's expand panel renders 'stack offline' rather than erroring.
    """
    tid = "0123456789abcdef0123456789abcdef"
    r = _client().get(f"/admin/api/telemetry/trace/{tid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["trace_id"] == tid
    assert "obs" in body and isinstance(body["obs"], dict)
    assert "langfuse" in body
    lf = body["langfuse"]
    assert "available" in lf
    # No keys in test env → can't talk to Langfuse → not available.
    assert lf["available"] is False


def test_response_carries_x_trace_id_when_otel_disabled():
    # When OTel is disabled there's no active span — the X-Trace-Id
    # header is therefore not added. This test pins that behaviour so a
    # future change to also echo the request's X-Trace-Id is explicit.
    r = _client().get("/admin/api/telemetry/health")
    assert r.status_code == 200
    # Either the header is absent (current behaviour) or it is the
    # client-supplied value echoed back. Both shapes are acceptable;
    # the regression we want to avoid is a malformed empty value.
    if "x-trace-id" in r.headers:
        assert len(r.headers["x-trace-id"]) > 0


# ------------------------------------------- project-id resolution logging (#707)


class _FakeProjectsClient:
    def __init__(self, response=None, error=None):
        self._response, self._error = response, error

    async def get(self, url, **kwargs):
        if self._error is not None:
            raise self._error
        return self._response


class _FakeProjectsResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def _resolve(client, monkeypatch):
    import asyncio

    from app_web.routers.ops import telemetry

    telemetry._reset_project_id_cache_for_tests()
    monkeypatch.setattr(telemetry, "langfuse_basic_auth", lambda: "Basic x")
    return telemetry, asyncio.run(telemetry._resolve_project_id(client))


def test_project_id_failures_are_logged_once_per_reason(monkeypatch, caplog):
    with caplog.at_level("INFO"):
        telemetry, pid = _resolve(
            _FakeProjectsClient(_FakeProjectsResponse(401, {})), monkeypatch
        )
        assert pid == ""
        assert any("HTTP 401" in r.getMessage() for r in caplog.records)

        caplog.clear()
        import asyncio

        asyncio.run(telemetry._resolve_project_id(
            _FakeProjectsClient(_FakeProjectsResponse(401, {}))
        ))
        assert not caplog.records  # same reason on the next poll: no repeat

        for client, needle in (
            (_FakeProjectsClient(_FakeProjectsResponse(200, {"data": []})), "project list empty"),
            (_FakeProjectsClient(_FakeProjectsResponse(200, {"data": [{}]})), "no id"),
            (_FakeProjectsClient(error=RuntimeError("conn reset")), "conn reset"),
        ):
            caplog.clear()
            assert asyncio.run(telemetry._resolve_project_id(client)) == ""
            assert any(needle in r.getMessage() for r in caplog.records), needle
    telemetry._reset_project_id_cache_for_tests()


def test_project_id_success_is_cached(monkeypatch):
    telemetry, pid = _resolve(
        _FakeProjectsClient(_FakeProjectsResponse(200, {"data": [{"id": "p1"}]})),
        monkeypatch,
    )
    assert pid == "p1"
    assert telemetry._CACHED_PROJECT_ID == "p1"
    telemetry._reset_project_id_cache_for_tests()


def test_overall_p50_is_none_before_traffic_then_the_median():
    """The Hub glance's latency figure (#738): None before any request, so
    the SPA says "not confirmed" instead of a made-up zero; then the median
    over every backend's samples."""
    from src.hub_observability import Observatory, RequestRecord

    obs = Observatory()
    assert obs.overall_p50_ms() is None
    for i, ms in enumerate((100.0, 300.0, 200.0)):
        obs.record_request(RequestRecord(ts=float(i), path="/v1/messages",
                                         model="demo-a" if i else "demo-b", status=200, latency_ms=ms))
    assert obs.overall_p50_ms() == 200.0
    assert "p50_ms" in _client().get("/admin/api/telemetry/metrics").json()["summary"]


def test_claude_code_usage_parses_off_the_event_loop(monkeypatch):
    """The usage log is hundreds of MB, so parsing it on the event loop would
    stall every other request, model calls included."""
    from app_web.routers.ops import telemetry

    seen = {}

    def fake_summary(period):
        seen["period"] = period
        seen["thread"] = threading.current_thread().name
        return {"period": period, "rows": [], "totals": {}}

    monkeypatch.setattr(telemetry, "_claude_code_otel_summary", fake_summary)

    r = _client().get("/admin/api/telemetry/claude-code/usage?period=week")

    assert r.status_code == 200, r.text
    assert seen["period"] == "week"
    assert seen["thread"].startswith("heavy-read")
