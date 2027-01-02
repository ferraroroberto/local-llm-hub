"""``WS /v1/audio/transcriptions/stream`` end to end against a fake whisper.

The fake backend needs to know where in the stream each posted window starts.
The test writes that into the audio itself: every sample's value is its 10 ms
tick since the stream began, so the first sample of a window gives its offset.
The fake then "hears" the scripted words that have finished by the window's end.
"""

from __future__ import annotations

import array
import io
import json
import os
import wave

os.environ.setdefault("LOCAL_LLM_HUB_HOST", "pc")

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from src import server as hub_server
from src.audio import server_audio_stream as stream_mod
from src.audio import transcription_glossary
from src.audio.server_audio_asr import router
from src.hub_observability import OBS

SCRIPT = [(" Hola", 0.1, 0.4), (",", 0.4, 0.45), (" buenos", 0.5, 0.9), (" días", 1.0, 1.4),
          (" Quiero", 1.6, 2.0), (" saber", 2.1, 2.5), (" qué", 2.6, 2.8), (" tiempo", 2.9, 3.3)]
DURATION_S = 3.6


def _pcm(seconds: float) -> bytes:
    n = int(seconds * 16000)
    return array.array("h", [(i // 160) % 32000 for i in range(n)]).tobytes()


class _Resp:
    def __init__(self, status, body, headers=None):
        self.status_code = status
        self.content = json.dumps(body).encode() if not isinstance(body, bytes) else body
        self.headers = headers or {"content-type": "application/json"}


class _FakeWhisper:
    """Answers each pass with the scripted words heard by the window's end."""

    def __init__(self, down_ports=(), status=200):
        self.calls = []
        self.down_ports = set(down_ports)
        self.status = status

    async def post(self, url, **kwargs):
        self.calls.append((url, kwargs["data"]))
        if any(f":{p}" in url for p in self.down_ports):
            raise httpx.ConnectError("refused")
        if self.status != 200:
            return _Resp(self.status, {"error": "nope"})
        with wave.open(io.BytesIO(kwargs["files"]["file"][1])) as w:
            frames = array.array("h", w.readframes(w.getnframes()))
        offset = frames[0] / 100 if frames else 0.0
        end = offset + len(frames) / 16000
        heard = [(t, s - offset, e - offset) for t, s, e in SCRIPT if s >= offset - 0.05 and e <= end]
        return _Resp(200, {"text": "".join(t for t, _, _ in heard), "segments": [
            {"text": "".join(t for t, _, _ in heard),
             "words": [{"word": t, "start": s, "end": e} for t, s, e in heard]}]})


@pytest.fixture
def hub(write_config, monkeypatch):
    write_config({
        "hub": {"port": 8000},
        "hosts": {"pc": {"platform": "win32", "default": True, "enabled": ["pk", "wa", "wb"]}},
        "models": {
            "pk": {"display_name": "pk", "backend": "whisper", "engine": "parakeet-server",
                   "port": 9003, "languages": ["en"]},
            "wa": {"display_name": "whisper-a", "backend": "whisper", "engine": "whisper-server", "port": 9001},
            "wb": {"display_name": "whisper-b", "backend": "whisper", "engine": "whisper-server", "port": 9002},
        },
        "roles": {"audio": {"transcribe": {"model_id": "pk", "fallback": ["wa", "wb"]}}},
    })
    monkeypatch.setenv("LOCAL_LLM_HUB_HOST", "pc")
    monkeypatch.setattr(transcription_glossary, "load_rules", lambda: [])
    monkeypatch.setattr(stream_mod, "ensure_backend_ready_or_503", lambda m: None)
    monkeypatch.setattr(hub_server, "_hub_get_token", lambda: "")
    fake = _FakeWhisper()
    monkeypatch.setattr(stream_mod, "get_async_client", lambda: fake)
    app = FastAPI()
    app.include_router(router)
    return TestClient(app), fake


def _stream(client, query="language=es", frame_s=0.1, seconds=DURATION_S, headers=None):
    """Send the clip in frames; collect every event until the socket closes."""
    events = []
    with client.websocket_connect(f"{stream_mod.STREAM_PATH}?{query}", headers=headers or {}) as ws:
        pcm = _pcm(seconds)
        step = int(frame_s * 32000)
        for i in range(0, len(pcm), step):
            ws.send_bytes(pcm[i:i + step])
        ws.send_text(json.dumps({"type": "end"}))
        try:
            while True:
                events.append(ws.receive_json())
        except WebSocketDisconnect:
            pass
    return events


def test_partials_then_final_with_the_whole_text(hub):
    client, fake = hub
    events = _stream(client)
    assert events[-1]["type"] == "final"
    assert events[-1]["text"] == "Hola, buenos días Quiero saber qué tiempo"
    assert events[-1]["model"] == "wa"
    for e in events[:-1]:
        assert e["type"] == "partial" and 0 <= e["stable_len"] <= len(e["text"])
    # Every pass went to the first streamable row, never the parakeet-shaped primary.
    assert fake.calls and all(":9001" in url for url, _ in fake.calls)


@pytest.mark.parametrize("language", ["es", "ca"])
def test_language_reaches_every_pass(hub, language):
    client, fake = hub
    events = _stream(client, query=f"language={language}")
    assert events[-1]["type"] == "final"
    assert {data["language"] for _, data in fake.calls} == {language}
    assert {data["response_format"] for _, data in fake.calls} == {"verbose_json"}


def test_partials_arrive_while_audio_is_still_sent(hub):
    """A partial is readable before ``end`` is sent."""
    client, _fake = hub
    with client.websocket_connect(f"{stream_mod.STREAM_PATH}?language=es") as ws:
        ws.send_bytes(_pcm(1.5))
        first = ws.receive_json()
        assert first["type"] == "partial" and first["text"].startswith("Hola")
        ws.send_text(json.dumps({"type": "end"}))
        while ws.receive_json()["type"] != "final":
            pass


def test_fails_over_to_the_next_whisper_row(hub):
    client, fake = hub
    fake.down_ports = {9001}
    events = _stream(client)
    assert events[-1]["type"] == "final" and events[-1]["model"] == "wb"


def test_whole_chain_down_is_backend_down(hub):
    client, fake = hub
    fake.down_ports = {9001, 9002}
    events = _stream(client)
    assert events[-1] == {"type": "error", "code": "backend_down",
                          "detail": "no backend in the chain answered (wa, wb)"}


def test_slow_backend_is_reported_as_slow(hub, monkeypatch):
    client, fake = hub

    async def _timeout(url, **kwargs):
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(fake, "post", _timeout)
    events = _stream(client)
    assert events[-1]["type"] == "error" and events[-1]["code"] == "backend_slow"


def test_explicit_model_that_cannot_stream_is_refused(hub):
    client, fake = hub
    events = _stream(client, query="language=es&model=pk")
    assert events[-1]["type"] == "error" and events[-1]["code"] == "no_streaming_backend"
    assert not fake.calls


def test_odd_byte_frame_is_a_bad_request(hub):
    client, _fake = hub
    with client.websocket_connect(f"{stream_mod.STREAM_PATH}?language=es") as ws:
        ws.send_bytes(b"\x00\x01\x02")
        assert ws.receive_json()["code"] == "bad_request"


def test_stream_records_one_ring_entry(hub):
    client, _fake = hub
    before = len(OBS.recent_requests(500))
    _stream(client, headers={"X-Client-Id": "tests/stream"})
    rows = OBS.recent_requests(500)
    assert len(rows) == before + 1
    row = rows[0]
    assert row["path"] == stream_mod.STREAM_PATH and row["status"] == 200
    assert row["served_model"] == "wa" and "client=tests/stream" in row["detail"]


def test_handshake_needs_the_token_from_off_this_machine(hub, monkeypatch):
    client, _fake = hub
    monkeypatch.setattr(hub_server, "_hub_get_token", lambda: "secret123")
    proxied = {"X-Forwarded-For": "203.0.113.5"}
    with pytest.raises(WebSocketDisconnect) as excinfo,             client.websocket_connect(f"{stream_mod.STREAM_PATH}?language=es", headers=proxied):
        pass
    assert excinfo.value.code == 1008
    ok = _stream(client, headers={**proxied, "Authorization": "Bearer secret123"})
    assert ok[-1]["type"] == "final"


def test_file_endpoint_is_unchanged(hub):
    """The streaming route sits beside the file endpoint, not over it."""
    paths = {(r.path, tuple(sorted(getattr(r, "methods", None) or ()))) for r in router.routes}
    assert ("/v1/audio/transcriptions", ("POST",)) in paths
    assert any(p == stream_mod.STREAM_PATH for p, _ in paths)


def test_final_text_is_saved_to_the_dictation_history(hub, monkeypatch):
    client, _fake = hub
    saves = []
    monkeypatch.setattr(stream_mod.dictation_history, "save_target",
                        lambda client_id: {"base_url": "x", "source": client_id.split("/")[0]})
    monkeypatch.setattr(stream_mod.dictation_history, "forward",
                        lambda target, text, **extra: saves.append((target["source"], text, extra)))
    _stream(client, headers={"x-client-id": "notes-app/voice"})
    assert saves == [("notes-app", "Hola, buenos días Quiero saber qué tiempo",
                      {"language": "es", "duration": DURATION_S})]
