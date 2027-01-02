"""Every dictation through the hub is saved in voice-transcriber's history.

The whisper backend and voice-transcriber are both faked: ``_post`` records
what would have been sent.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import threading
import types
import wave

import pytest

from src.audio import dictation_history, server_audio_asr, transcription_glossary


class _Upstream:
    status_code = 200
    content = json.dumps({"text": " hello there "}).encode()
    headers = {"content-type": "application/json"}


class _Whisper:
    async def post(self, url, **kwargs):
        return _Upstream()


class _Req:
    def __init__(self, body, headers):
        self._body = body
        self.headers = headers
        self.state = types.SimpleNamespace()

    async def body(self):
        return self._body


def _upload() -> bytes:
    clip = io.BytesIO()
    with wave.open(clip, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(b"\0\0" * 32000)
    return (b'--x\r\nContent-Disposition: form-data; name="language"\r\n\r\nes-ES\r\n'
            b'--x\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n\r\n'
            + clip.getvalue() + b"\r\n--x--\r\n")


@pytest.fixture
def history(tmp_path, monkeypatch, write_config):
    """A one-whisper hub with forwarding on; returns the saves it makes."""
    write_config({
        "hub": {"port": 8000},
        "hosts": {"pc": {"platform": "win32", "default": True, "enabled": ["wa"]}},
        "models": {"wa": {"display_name": "whisper-a", "backend": "whisper",
                          "engine": "whisper-server", "port": 9001}},
        "roles": {"audio": {"transcribe": {"model_id": "wa"}}},
    })
    monkeypatch.setenv("LOCAL_LLM_HUB_HOST", "pc")
    monkeypatch.setattr(transcription_glossary, "load_rules", lambda: [])
    monkeypatch.setattr(server_audio_asr, "get_async_client", lambda: _Whisper())
    monkeypatch.setattr(server_audio_asr, "ensure_backend_ready_or_503", lambda m: None)
    config = tmp_path / "dictation_history.json"
    config.write_text(json.dumps({
        "enabled": True, "base_url": "https://127.0.0.1:1/",
        "skip_client_ids": ["muted-app", "other/quiet-feature"],
    }), encoding="utf-8")
    monkeypatch.setattr(dictation_history, "CONFIG_PATH", config)
    monkeypatch.delenv(dictation_history.ENV_SWITCH)
    saves = []
    monkeypatch.setattr(dictation_history, "_post", lambda url, payload: saves.append((url, payload)))
    return saves


def _dictate(headers):
    async def run():
        response = await server_audio_asr._proxy_audio(
            _Req(_upload(), {"content-type": "multipart/form-data; boundary=x", **headers}),
            default_role="audio_transcribe", ctx_path="/v1/audio/transcriptions")
        returned_before_save = bool(dictation_history._PENDING)
        await asyncio.gather(*dictation_history._PENDING)
        return response, returned_before_save

    return asyncio.run(run())


def test_dictation_is_saved_under_the_calling_app(history):
    _dictate({"x-client-id": "notes-app/memo"})
    assert history == [("https://127.0.0.1:1/api/save-text", {
        "text": "hello there", "source": "notes-app", "language": "es", "duration_seconds": 2.0,
    })]


@pytest.mark.parametrize("headers", [
    {"x-client-id": "voice-transcriber/transcribe"},
    {"x-client-id": "local-llm-hub/model-ping"},
    {"x-client-id": "muted-app/anything"},
    {"x-client-id": "other/quiet-feature"},
    {"x-client-id": "notes-app/memo", dictation_history.RELAYED_HEADER: "1"},
])
def test_own_skipped_and_relayed_calls_are_not_saved(history, headers):
    response, _ = _dictate(headers)
    assert response.status_code == 200 and history == []


def test_history_down_costs_the_caller_nothing_and_logs_one_line(history, monkeypatch, caplog):
    release = threading.Event()

    def down(url, payload):
        release.wait(5)
        raise ConnectionError("refused")

    monkeypatch.setattr(dictation_history, "_post", down)

    async def run():
        response = await server_audio_asr._proxy_audio(
            _Req(_upload(), {"x-client-id": "notes-app/memo"}),
            default_role="audio_transcribe", ctx_path="/v1/audio/transcriptions")
        # The response is here while the save is still blocked.
        assert response.status_code == 200 and dictation_history._PENDING
        release.set()
        await asyncio.gather(*dictation_history._PENDING)

    with caplog.at_level(logging.INFO, logger=dictation_history.__name__):
        asyncio.run(run())
    assert [r.getMessage() for r in caplog.records if r.name == dictation_history.__name__] == [
        "ℹ️ dictation from notes-app not saved to history: ConnectionError: refused"]


def test_a_hop_to_a_peer_hub_is_marked_so_it_is_saved_once():
    target = types.SimpleNamespace(port=9001, id="wa", api_key=None)
    send = {"content": b"", "headers": {}}
    _url, kwargs = server_audio_asr._candidate_request(
        target, send, "/v1/audio/transcriptions", "http://peer.invalid:8000", False)
    assert kwargs["headers"][dictation_history.RELAYED_HEADER] == "1"
