"""Language-aware audio routing: a transcription goes to a backend that
honours the caller's ``language`` hint.

A row's ``languages:`` lists the explicit hints it can honour; a row without
one (whisper) honours any. Parakeet auto-detects and takes no hint, so it
declares ``languages: [en]``: a role request with ``language=es`` skips it to
the next chain member, and an explicit ``model=parakeet`` with ``language=es``
is refused instead of answered with a transcript in the wrong language.

The backends are faked at the httpx client, as in ``test_audio_failover``; the
request is a real multipart body so the form-parsing paths run for real.
"""

from __future__ import annotations

import asyncio
import io
import logging
import wave

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from src.audio import server_audio_asr, transcription_glossary
from src.hub_observability import ObservabilityCtx

_BOUNDARY = "langtestboundary"


def _config(write_config, monkeypatch, *, remote_whisper: bool = False) -> None:
    whisper = {"display_name": "whisper-turbo", "backend": "whisper",
               "engine": "whisper-server", "port": 9002}
    hosts = {"pc": {"platform": "win32", "default": True, "enabled": ["parakeet", "whisper"]}}
    if remote_whisper:
        whisper["host"] = "peer"
        hosts["peer"] = {"platform": "darwin", "address": "10.0.0.9", "enabled": ["whisper"]}
    write_config({
        "hub": {"port": 8000},
        "hosts": hosts,
        "models": {
            "parakeet": {"display_name": "parakeet-tdt", "backend": "whisper",
                         "engine": "parakeet-server", "port": 9001, "languages": ["en"]},
            "whisper": whisper,
        },
        "roles": {"audio": {"transcribe": {"model_id": "parakeet", "fallback": ["whisper"]}}},
    })
    monkeypatch.setenv("LOCAL_LLM_HUB_HOST", "pc")
    monkeypatch.setattr(transcription_glossary, "load_rules", lambda: [])
    monkeypatch.setattr(
        server_audio_asr, "remote_base_url",
        lambda m: "http://10.0.0.9:8000" if remote_whisper and m.id == "whisper" else None)


def _spanish_clip() -> bytes:
    """A short 16 kHz mono wav standing in for a Spanish dictation."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 1600)
    return buf.getvalue()


def _multipart(fields: dict) -> bytes:
    parts = []
    for name, value in fields.items():
        parts.append(
            f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
            .encode())
    parts.append(
        f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="es.wav"\r\n'
        f"Content-Type: audio/wav\r\n\r\n".encode() + _spanish_clip() + b"\r\n")
    parts.append(f"--{_BOUNDARY}--\r\n".encode())
    return b"".join(parts)


def _request(fields: dict) -> Request:
    body = _multipart(fields)
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http", "method": "POST", "path": "/v1/audio/transcriptions",
        "headers": [(b"content-type", f"multipart/form-data; boundary={_BOUNDARY}".encode())],
        "query_string": b"",
    }
    req = Request(scope, receive)
    req.state.obs_ctx = ObservabilityCtx()
    return req


class _Resp:
    def __init__(self, text: str):
        self.status_code = 200
        self.content = ('{"text":"%s"}' % text).encode()
        self.headers = {"content-type": "application/json"}


class _Client:
    def __init__(self):
        self.calls = []

    async def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return _Resp("parakeet" if ":9001" in url else "whisper")


def _run(monkeypatch, fields: dict):
    client = _Client()
    monkeypatch.setattr(server_audio_asr, "get_async_client", lambda: client)
    req = _request(fields)
    resp = asyncio.run(server_audio_asr._proxy_audio(
        req, default_role="audio_transcribe", ctx_path="/v1/audio/transcriptions"))
    return req, resp, client


def test_role_request_in_spanish_is_served_by_whisper(monkeypatch, write_config, caplog):
    _config(write_config, monkeypatch)
    with caplog.at_level(logging.INFO, logger="src.audio.language_routing"):
        req, resp, client = _run(monkeypatch, {"language": "es"})
    assert resp.status_code == 200
    assert [url for url, _ in client.calls] == ["http://127.0.0.1:9002/v1/audio/transcriptions"]
    assert resp.headers["x-hub-served-model"] == "whisper"
    assert req.state.obs_ctx.served_model == "whisper"
    assert any("language skip" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("fields", [{"language": "en"}, {"language": "EN-us"}, {}, {"language": "auto"}])
def test_english_or_no_hint_keeps_parakeet(monkeypatch, write_config, fields):
    _config(write_config, monkeypatch)
    req, resp, client = _run(monkeypatch, fields)
    assert [url for url, _ in client.calls] == ["http://127.0.0.1:9001/v1/audio/transcriptions"]
    assert resp.headers["x-hub-served-model"] == "parakeet"


def test_explicit_parakeet_in_spanish_is_refused(monkeypatch, write_config):
    _config(write_config, monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _run(monkeypatch, {"model": "parakeet", "language": "es"})
    assert exc.value.status_code == 400
    assert "parakeet" in exc.value.detail and "'es'" in exc.value.detail


def test_skipped_role_hop_to_a_peer_names_the_model_and_carries_the_language(
    monkeypatch, write_config,
):
    """A peer hub re-resolves a model-less role body against its own chain, so
    after a language skip the hop names the model it chose: an older peer would
    otherwise route the Spanish clip straight back to parakeet."""
    _config(write_config, monkeypatch, remote_whisper=True)
    req, resp, client = _run(monkeypatch, {"language": "es"})
    (url, kwargs), = client.calls
    assert url == "http://10.0.0.9:8000/v1/audio/transcriptions"
    assert kwargs["data"]["model"] == "whisper"
    assert kwargs["data"]["language"] == "es"
    assert "file" in kwargs["files"]


def test_unskipped_role_hop_still_lets_the_peer_resolve(monkeypatch, write_config):
    """No skip, no pin: the raw body goes through with the language intact."""
    _config(write_config, monkeypatch)
    _, _, client = _run(monkeypatch, {"language": "en"})
    (_, kwargs), = client.calls
    assert b'name="language"\r\n\r\nen' in kwargs["content"]
    assert b'name="model"' not in kwargs["content"]
