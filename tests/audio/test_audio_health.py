"""Regression tests for issue #147: whisper proxy 502 when :8090 is down.

Two behaviours are pinned:

1. When the whisper backend port refuses the connection (whisper-server not
   running), the proxy returns a *distinct* ``503`` naming the port and saying
   the backend isn't running — not the opaque
   ``502 "whisper upstream error: All connection attempts failed"`` that gave
   downstream consumers no way to tell "down" from "in flight past timeout".
2. ``GET /v1/audio/health`` lets a consumer preflight backend liveness without
   sending a doomed transcription: 200 + ``status=ok`` when reachable, 503 +
   ``status=degraded`` when at least one audio backend is down.
"""

from __future__ import annotations

import os

from tests._hub_host import HUB_HOST

os.environ.setdefault("LOCAL_LLM_HUB_HOST", HUB_HOST)

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src import server as server_mod  # noqa: E402


def _minimal_wav_bytes() -> bytes:
    import io as _io
    import wave

    buf = _io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 100)
    return buf.getvalue()


def _patch_async_client_raising(monkeypatch, exc: Exception) -> None:
    """Make the AsyncClient used inside _proxy_audio raise on POST."""

    class _RaisingAsyncClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kwargs):
            raise exc

    import httpx as _httpx_mod
    monkeypatch.setattr(_httpx_mod, "AsyncClient", _RaisingAsyncClient)


# ---------------------------------------------------------------------------
# 1. Distinct error on connection failure
# ---------------------------------------------------------------------------

def test_connect_error_returns_distinct_503(monkeypatch):
    """A refused connection to whisper-server → 503 naming the port, not 502."""
    _patch_async_client_raising(
        monkeypatch, httpx.ConnectError("All connection attempts failed")
    )

    client = TestClient(server_mod.app)
    resp = client.post(
        "/v1/audio/transcriptions",
        files={"file": ("audio.wav", _minimal_wav_bytes(), "audio/wav")},
    )

    assert resp.status_code == 503, resp.text
    detail = resp.json()["detail"]
    assert "whisper-server not running" in detail
    assert "All connection attempts failed" not in detail


def test_transient_httperror_stays_502(monkeypatch):
    """A non-connect upstream error (e.g. read failure) stays a 502."""
    _patch_async_client_raising(monkeypatch, httpx.ReadError("stream broke"))

    client = TestClient(server_mod.app)
    resp = client.post(
        "/v1/audio/transcriptions",
        files={"file": ("audio.wav", _minimal_wav_bytes(), "audio/wav")},
    )

    assert resp.status_code == 502, resp.text
    assert "whisper-server upstream error" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# 2. Preflight health endpoint
# ---------------------------------------------------------------------------

def _fake_listeners(monkeypatch, ports=None) -> None:
    """Make the port snapshot say a process listens on ``ports`` (every port
    when ``None``): a row with nothing listening is reported down without a probe."""

    class _Listeners(dict):
        def get(self, port, default=None):
            return [4242] if ports is None or port in ports else default

    monkeypatch.setattr(
        "src.process.server_process.snapshot_listening_pids", lambda: _Listeners()
    )


def test_audio_health_ok_when_reachable(monkeypatch):
    """All audio backends reachable → 200 + status=ok."""
    _fake_listeners(monkeypatch)
    monkeypatch.setattr(
        "src.process.backend_process.is_reachable", lambda m, timeout=1.0: True
    )

    client = TestClient(server_mod.app)
    resp = client.get("/v1/audio/health")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ok"
    assert body["backends"], "expected at least one enabled audio backend"
    assert all(b["reachable"] for b in body["backends"])
    # Every reported backend names a concrete port to preflight against.
    assert all(isinstance(b["port"], int) for b in body["backends"])


def test_audio_health_degraded_when_down(monkeypatch):
    """A down audio backend → 503 + status=degraded (preflight catches it)."""
    monkeypatch.setattr(
        "src.process.backend_process.is_reachable", lambda m, timeout=1.0: False
    )

    client = TestClient(server_mod.app)
    resp = client.get("/v1/audio/health")

    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body["status"] == "degraded"
    assert any(not b["reachable"] for b in body["backends"])


def test_audio_health_reports_idle_on_demand_row_as_ok_not_degraded(monkeypatch):
    """Regression (#618): an idle `startup: on_demand` row is unloaded by
    design, not down — the first real request would load it. It must get its
    own state and drop out of the ok/degraded verdict, not read as an outage."""
    from src.model_registry import STARTUP_ON_DEMAND, Model

    idle_row = Model(
        id="tts_idle", display_name="tts_idle", backend="tts",
        engine="tts-server", port=9999, startup=STARTUP_ON_DEMAND,
    )
    monkeypatch.setattr("src.model_registry.local_models", lambda: [idle_row])
    monkeypatch.setattr("src.process.backend_process.is_reachable", lambda m, timeout=1.0: False)

    client = TestClient(server_mod.app)
    resp = client.get("/v1/audio/health")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ok"
    assert body["backends"] == [{
        "id": "tts_idle", "backend": "tts", "port": 9999,
        "reachable": False, "state": "idle",
    }]


def test_audio_health_stays_degraded_when_an_eager_row_is_down(monkeypatch):
    """An idle on-demand row never masks a genuinely down eager backend."""
    from src.model_registry import STARTUP_EAGER, STARTUP_ON_DEMAND, Model

    idle_row = Model(
        id="tts_idle", display_name="tts_idle", backend="tts",
        engine="tts-server", port=9999, startup=STARTUP_ON_DEMAND,
    )
    eager_row = Model(
        id="whisper_eager", display_name="whisper_eager", backend="whisper",
        port=9998, startup=STARTUP_EAGER,
    )
    monkeypatch.setattr(
        "src.model_registry.local_models", lambda: [idle_row, eager_row]
    )
    monkeypatch.setattr("src.process.backend_process.is_reachable", lambda m, timeout=1.0: False)

    client = TestClient(server_mod.app)
    resp = client.get("/v1/audio/health")

    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body["status"] == "degraded"


def test_audio_health_probes_backends_concurrently_not_one_after_another(monkeypatch):
    """Several unreachable rows must cost one probe timeout, not their sum: a
    consumer preflights with a short timeout and gives up on a slow answer."""
    import time

    from src.model_registry import STARTUP_EAGER, Model

    rows = [
        Model(
            id=f"whisper_slow_{i}", display_name=f"whisper_slow_{i}",
            backend="whisper", port=9900 + i, startup=STARTUP_EAGER,
        )
        for i in range(6)
    ]
    probe_seconds = 0.4
    _fake_listeners(monkeypatch)

    def slow_down(m, timeout=1.0):
        time.sleep(probe_seconds)
        return False

    monkeypatch.setattr("src.model_registry.local_models", lambda: rows)
    monkeypatch.setattr("src.process.backend_process.is_reachable", slow_down)

    client = TestClient(server_mod.app)
    started = time.monotonic()
    resp = client.get("/v1/audio/health")
    elapsed = time.monotonic() - started

    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert [b["id"] for b in body["backends"]] == [r.id for r in rows]
    assert elapsed < probe_seconds * 2, (
        f"{len(rows)} probes of {probe_seconds}s took {elapsed:.2f}s: serial, not concurrent"
    )


def test_audio_health_skips_the_probe_for_a_row_nothing_listens_on(monkeypatch):
    """A closed loopback port costs a whole probe timeout, so a row with no
    listener is reported down from the port snapshot alone; the row that does
    listen is still probed."""
    from src.model_registry import STARTUP_EAGER, Model

    listening_row = Model(
        id="whisper_up", display_name="whisper_up", backend="whisper",
        engine="whisper-server", port=9801,
        startup=STARTUP_EAGER,
    )
    closed_row = Model(
        id="whisper_closed", display_name="whisper_closed", backend="whisper",
        engine="whisper-server", port=9802,
        startup=STARTUP_EAGER,
    )
    probed: list = []

    def record(m, timeout=1.0):
        probed.append(m.id)
        return True

    _fake_listeners(monkeypatch, ports={9801})
    monkeypatch.setattr(
        "src.model_registry.local_models", lambda: [listening_row, closed_row]
    )
    monkeypatch.setattr("src.process.backend_process.is_reachable", record)

    client = TestClient(server_mod.app)
    resp = client.get("/v1/audio/health")

    assert probed == ["whisper_up"]
    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body["status"] == "degraded"
    assert [(b["id"], b["reachable"]) for b in body["backends"]] == [
        ("whisper_up", True), ("whisper_closed", False),
    ]
