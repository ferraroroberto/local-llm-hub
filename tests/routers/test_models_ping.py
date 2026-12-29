"""Models-tab Ping is protocol-aware, and whisper reachability is correct.

Two coupled fixes (issue #46, also resolving the #39 reachability finding):

  * ``is_reachable`` used ``model.url.rstrip("/v1")`` — ``str.rstrip`` strips
    a *character set*, so a whisper port ending in ``1`` (``:8091``) got its
    last digit eaten, the probe hit a dead ``:809``, and the translate row's
    Ping icon stayed dimmed. The fix uses ``removesuffix``.
  * ``model_ping`` always sent a chat request, which whisper (an ASR backend)
    rejects with ``400``. Whisper rows now get a real audio-transcription
    probe; chat/llama-server/claude rows keep the chat probe.
"""

from __future__ import annotations

import os

from tests._hub_host import HUB_HOST

os.environ.setdefault("LOCAL_LLM_HUB_HOST", HUB_HOST)

import wave  # noqa: E402
from io import BytesIO  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src.model_registry import Model  # noqa: E402
from src.process import backend_process as bp  # noqa: E402

# --------------------------------------------------------------------------
# is_reachable: the port-mangling regression
# --------------------------------------------------------------------------

def test_is_reachable_whisper_probes_correct_port(monkeypatch):
    """:8091 must be probed as :8091, not the mangled :809."""
    captured = {}

    class _Resp:
        status_code = 200

    class _FakeClient:
        def get(self, url, timeout=None):
            captured["url"] = url
            return _Resp()

    # is_reachable routes through the shared pooled client (issue #450), not
    # a bare httpx.get — patch the client getter, not httpx itself.
    monkeypatch.setattr(bp, "get_sync_client", lambda: _FakeClient())

    m = Model(
        id="whisper_translate",
        display_name="whisper-medium-translate",
        backend="whisper",
        engine="whisper-server",
        port=8091,
    )
    assert bp.is_reachable(m, timeout=0.1) is True
    assert captured["url"] == "http://127.0.0.1:8091/"


def test_silent_wav_is_decodable():
    """The ping probe clip must be a valid mono 16-bit PCM WAV."""
    from app_web.routers.catalog.models import _silent_wav

    data = _silent_wav()
    with wave.open(BytesIO(data), "rb") as w:
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2
        assert w.getframerate() == 16000
        assert w.getnframes() > 0


# --------------------------------------------------------------------------
# model_ping: protocol-aware probe routing
# --------------------------------------------------------------------------

class _FakePingResp:
    status_code = 200
    is_success = True
    text = "{}"

    def json(self):
        return {"text": ""}


def _patch_async_client(monkeypatch, calls: list):
    """Replace httpx.AsyncClient so the ping makes no real network call."""

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kwargs):
            calls.append({"url": url, "kwargs": kwargs})
            return _FakePingResp()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)


def _admin_client() -> TestClient:
    from app_web.server import create_app

    return TestClient(create_app())


def test_whisper_ping_probes_audio_endpoint(monkeypatch):
    """A whisper row pings the audio transcription endpoint with a file."""
    calls: list = []
    _patch_async_client(monkeypatch, calls)

    resp = _admin_client().post("/api/models/whisper/ping")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True

    assert len(calls) == 1
    assert calls[0]["url"].endswith("/v1/audio/transcriptions")
    assert "files" in calls[0]["kwargs"]
    assert calls[0]["kwargs"]["data"]["model"] == "whisper-large-v3-turbo"


def test_chat_ping_probes_messages_endpoint(monkeypatch):
    """A chat row still pings /v1/messages with a 1-token prompt."""
    calls: list = []
    _patch_async_client(monkeypatch, calls)

    resp = _admin_client().post("/api/models/qwen35_4b/ping")
    assert resp.status_code == 200

    assert len(calls) == 1
    assert calls[0]["url"].endswith("/v1/messages")
    assert calls[0]["kwargs"]["json"]["max_tokens"] == 1


def _tts_model() -> Model:
    return Model(id="piper_test", display_name="piper-test", backend="tts")


def test_tts_ping_probes_speech_endpoint_and_counts_audio_bytes(monkeypatch):
    """A tts row synthesizes through /v1/audio/speech; the audio body is
    reported as a byte count, never parsed as JSON."""
    calls: list = []
    _patch_async_client(monkeypatch, calls)
    monkeypatch.setattr(_FakePingResp, "content", b"RIFF" + b"\x00" * 60, raising=False)
    monkeypatch.setattr(bp, "resolve_model_by_id", lambda model_id: _tts_model())

    resp = _admin_client().post("/api/models/piper_test/ping")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["usage"] == {"audio_bytes": 64}

    assert len(calls) == 1
    assert calls[0]["url"].endswith("/v1/audio/speech")
    assert calls[0]["kwargs"]["json"]["model"] == "piper-test"


def test_ping_transport_error_is_a_status_zero_envelope(monkeypatch):
    """A probe that never gets an HTTP response reports status 0 + the error."""

    class _RaisingClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kwargs):
            raise httpx.ConnectError("hub unreachable")

    monkeypatch.setattr(httpx, "AsyncClient", _RaisingClient)

    resp = _admin_client().post("/api/models/qwen35_4b/ping")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert body["status"] == 0
    assert body["error"] == "hub unreachable"
    assert body["latency_ms"] >= 0


def test_ping_latency_excludes_client_construction(monkeypatch):
    """latency_ms is the backend's response time: building the httpx client
    (~0.26 s of SSL context on the reference box, #165) happens before the
    clock starts (#710)."""
    import time

    class _SlowToBuildClient:
        def __init__(self, *a, **k):
            time.sleep(0.25)

        is_closed = False

        async def post(self, url, **kwargs):
            return _FakePingResp()

    monkeypatch.setattr(httpx, "AsyncClient", _SlowToBuildClient)
    resp = _admin_client().post("/api/models/whisper/ping")
    assert resp.status_code == 200
    assert resp.json()["latency_ms"] < 150


# --------------------------------------------------------------------------
# Image rows: the ping is the ComfyUI server's liveness, never a request
# --------------------------------------------------------------------------

def _ping_image_row(monkeypatch, *, reachable: bool) -> tuple:
    calls: list = []
    _patch_async_client(monkeypatch, calls)
    monkeypatch.setattr(bp, "is_reachable", lambda model, timeout=1.5: reachable)
    monkeypatch.setattr(
        bp, "start", lambda *a, **k: (_ for _ in ()).throw(AssertionError("ping must not start"))
    )
    resp = _admin_client().post("/api/models/flux2_klein/ping")
    assert resp.status_code == 200
    return resp.json(), calls


def test_image_ping_succeeds_without_sending_a_request(monkeypatch):
    body, calls = _ping_image_row(monkeypatch, reachable=True)
    assert (body["ok"], body["status"], body["error"]) == (True, 200, "")
    assert calls == []


def test_image_ping_reports_a_server_that_does_not_answer(monkeypatch):
    body, calls = _ping_image_row(monkeypatch, reachable=False)
    assert (body["ok"], body["status"]) == (False, 503)
    assert "not answering" in body["error"]
    assert calls == []


def test_image_ping_of_another_hosts_row_is_forwarded(monkeypatch):
    from app_web.routers.catalog import models as models_router

    forwarded: list = []

    async def _forward(target, method, suffix, **kwargs):
        forwarded.append((target.id, method, suffix))
        return {"ok": True, "status": 200}

    monkeypatch.setattr(models_router, "remote_base_url", lambda model: "http://peer:8000")
    monkeypatch.setattr(models_router, "_forward_admin_call", _forward)

    resp = _admin_client().post("/api/models/flux2_klein/ping")
    assert resp.json()["ok"] is True
    assert forwarded == [("flux2_klein", "POST", "/ping")]


@pytest.mark.parametrize(
    "payload",
    [
        {"type": "error", "error": {"type": "api_error", "message": "model failed to load"}},
        {"detail": "model failed to load"},
    ],
)
def test_failed_ping_carries_the_hub_message_from_either_shape(monkeypatch, payload):
    calls: list = []
    _patch_async_client(monkeypatch, calls)
    monkeypatch.setattr(_FakePingResp, "status_code", 500)
    monkeypatch.setattr(_FakePingResp, "is_success", False)
    monkeypatch.setattr(_FakePingResp, "json", lambda self: payload)

    body = _admin_client().post("/api/models/qwen35_4b/ping").json()
    assert body["error"] == "model failed to load"
