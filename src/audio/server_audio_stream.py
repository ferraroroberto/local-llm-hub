"""Streaming transcription: ``WS /v1/audio/transcriptions/stream``.

The caller sends 16 kHz mono s16le PCM as binary frames and a text
``{"type": "end"}`` when speech stops. The hub answers ``partial`` events while
audio arrives and one ``final`` event, then closes. Wire contract:
``docs/clients/api-usage.md`` ("Streaming transcription").

whisper-server cannot stream, so every pass re-posts the uncommitted tail of
the audio to an ordinary whisper backend (:mod:`.stream_window` owns the
window and the commit rule). Only ``whisper-server`` rows can serve it: they
return the word timestamps the commit rule needs, and they honour
``language``. The backend is picked from the same ``roles.audio.transcribe``
chain, host chain included, as the file endpoint, which stays unchanged.

``BaseHTTPMiddleware`` never sees a websocket, so the bearer gate and the ring
entry the HTTP routes get from middleware are applied here by hand.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional, Set

import httpx
from fastapi import HTTPException, WebSocket, WebSocketDisconnect

from src.concurrency.pools import ACTION, run_on

from .. import on_demand as _on_demand
from ..fleet.remote_proxy import remote_base_url
from ..http_client import get_async_client
from ..hub_observability import OBS, RequestRecord, error_class_for_status
from ..model_registry import Model
from ..server_common import ensure_backend_ready_or_503
from . import dictation_history
from .language_routing import route_by_language
from .server_audio_asr import (
    _addresses_role,
    _candidate_request,
    _served_identity,
    _whisper_chain_for_request,
    router,
)
from .stream_window import SAMPLE_WIDTH, StreamWindow

logger = logging.getLogger(__name__)

STREAM_PATH = "/v1/audio/transcriptions/stream"
# A pass is started once this much new audio has arrived since the last one.
PASS_STEP_S = 0.5
# Caps that keep one socket from holding unbounded memory or a backend forever.
MAX_FRAME_BYTES = 64 * 1024
MAX_STREAM_S = 120.0
# A pass decodes a few seconds of audio; one that takes longer than this is a
# stuck backend, reported as "backend_slow" rather than waited on.
PASS_READ_TIMEOUT_S = 30.0
_STREAMING_ENGINE = "whisper-server"

# Error codes on the wire, each with the ring status it is recorded under and
# the websocket close code it ends the socket with.
_ERRORS = {
    "bad_request": (400, 1008),
    "no_streaming_backend": (400, 1008),
    "not_served_here": (503, 1011),
    "backend_down": (503, 1011),
    "backend_slow": (504, 1011),
    "backend_error": (502, 1011),
}


class StreamError(Exception):
    """A failure the caller is told about in an ``error`` event."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _language_code(raw: str) -> Optional[str]:
    """``EN-us`` → ``en``; ``None`` for no hint or ``auto``."""
    code = raw.strip().lower().replace("_", "-").split("-", 1)[0]
    return None if code in ("", "auto") else code


def streaming_chain(model_name: str, language: Optional[str]) -> List[Model]:
    """Backends that can serve a stream for this request, in failover order.

    Same resolution as the file endpoint (a concrete ``model`` is strict, a role
    or unknown name takes the transcribe role chain), narrowed to rows that
    return word timestamps and then to rows that honour ``language``.
    """
    try:
        chain = _whisper_chain_for_request(model_name, default_role="audio_transcribe")
    except HTTPException as exc:
        code = "not_served_here" if exc.status_code == 503 else "bad_request"
        raise StreamError(code, str(exc.detail)) from exc
    streamable = [m for m in chain if m.engine == _STREAMING_ENGINE]
    if not streamable:
        names = ", ".join(m.id for m in chain) or "none"
        raise StreamError(
            "no_streaming_backend",
            f"no backend that can stream serves this request (candidates: {names}); "
            f"streaming needs a whisper-server row",
        )
    try:
        kept, _skipped = route_by_language(
            streamable, language, explicit=not _addresses_role(model_name),
            requested=model_name or "audio_transcribe",
        )
    except HTTPException as exc:
        raise StreamError("no_streaming_backend", str(exc.detail)) from exc
    return kept


class StreamSession:
    """One socket: receives frames, runs passes, reports partials and the final."""

    def __init__(self, websocket: WebSocket, chain: List[Model], language: Optional[str]) -> None:
        self.ws = websocket
        self.chain = chain
        self.language = language or "auto"
        self.window = StreamWindow()
        self.passes = 0
        self.served_idx = 0
        self.served_model = ""
        self.served_host = ""
        self._ready: Set[str] = set()
        self._wake = asyncio.Event()
        self._ended = False
        self._client = get_async_client()

    # ---------------------------------------------------------- backend
    async def _post(self, target: Model, wav: bytes, is_last: bool) -> Optional[Dict[str, Any]]:
        """One decode on one candidate; ``None`` when it is down (fail over)."""
        remote = remote_base_url(target)
        if remote is None and target.id not in self._ready:
            try:
                await run_on(ACTION, ensure_backend_ready_or_503, target)
            except HTTPException as exc:
                logger.warning("⚠️ stream: %s could not be started: %s", target.id, exc.detail)
                return None
            self._ready.add(target.id)
        send = {
            "files": {"file": ("window.wav", wav, "audio/wav")},
            "data": {"language": self.language, "response_format": "verbose_json"},
            "pin_model": True,
        }
        url, kwargs = _candidate_request(target, send, "/v1/audio/transcriptions", remote, not is_last)
        kwargs["timeout"] = httpx.Timeout(4.0 if not is_last else 30.0, read=PASS_READ_TIMEOUT_S,
                                          write=30.0, pool=10.0)
        with _on_demand.tracking(target, remote):
            try:
                upstream = await self._client.post(url, **kwargs)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                logger.warning("⚠️ stream: %s unreachable: %s", target.id, type(exc).__name__)
                return None
            except httpx.TimeoutException as exc:
                raise StreamError("backend_slow", f"{target.id} did not answer a pass within "
                                  f"{PASS_READ_TIMEOUT_S:.0f}s ({type(exc).__name__})") from exc
            except httpx.HTTPError as exc:
                logger.warning("⚠️ stream: %s failed: %s", target.id, type(exc).__name__)
                return None
        if upstream.status_code >= 500:
            logger.warning("⚠️ stream: %s answered %s", target.id, upstream.status_code)
            return None
        if upstream.status_code != 200:
            raise StreamError("backend_error", f"{target.id} answered {upstream.status_code}: "
                              f"{upstream.content[:200].decode('utf-8', 'replace')}")
        try:
            result = json.loads(upstream.content)
        except ValueError as exc:
            raise StreamError("backend_error", f"{target.id} answered non-JSON") from exc
        self.served_model, self.served_host = _served_identity(target, upstream, remote=bool(remote))
        return result if isinstance(result, dict) else {}

    async def _decode(self, wav: bytes) -> Dict[str, Any]:
        """Decode on the current candidate, failing over down the chain; the
        stream stays on whichever candidate answered."""
        for idx in range(self.served_idx, len(self.chain)):
            target = self.chain[idx]
            result = await self._post(target, wav, idx == len(self.chain) - 1)
            if result is not None:
                if idx != self.served_idx:
                    logger.info("🔁 stream failover: now served by %s", target.id)
                self.served_idx = idx
                self.passes += 1
                return result
        raise StreamError("backend_down", "no backend in the chain answered ("
                          + ", ".join(m.id for m in self.chain) + ")")

    # ------------------------------------------------------------- loops
    async def _receive(self) -> None:
        """Read frames until ``end``; returns normally on ``end``."""
        while True:
            msg = await self.ws.receive()
            if msg.get("type") == "websocket.disconnect":
                raise WebSocketDisconnect(msg.get("code", 1000))
            frame = msg.get("bytes")
            if frame is not None:
                if len(frame) % SAMPLE_WIDTH or len(frame) > MAX_FRAME_BYTES:
                    raise StreamError("bad_request", "audio frames are 16 kHz mono s16le PCM, "
                                      f"an even number of bytes up to {MAX_FRAME_BYTES}")
                self.window.add_pcm(frame)
                if self.window.total_seconds > MAX_STREAM_S:
                    raise StreamError("bad_request", f"stream longer than {MAX_STREAM_S:.0f}s")
                self._wake.set()
                continue
            try:
                control = json.loads(msg.get("text") or "")
            except ValueError:
                control = None
            if isinstance(control, dict) and control.get("type") == "end":
                return
            raise StreamError("bad_request", 'text frames must be {"type": "end"}')

    async def _decode_loop(self) -> None:
        """Run a pass whenever enough new audio has arrived; one at a time."""
        while not self._ended:
            await self._wake.wait()
            self._wake.clear()
            if self._ended or self.window.seconds_since_last_pass() < PASS_STEP_S:
                continue
            wav, offset, covered = self.window.snapshot()
            result = await self._decode(wav)
            partial = self.window.apply_pass(result, offset, covered)
            if partial.text and not self._ended:
                await self.ws.send_json({"type": "partial", "text": partial.text,
                                         "stable_len": partial.stable_len})

    async def run(self) -> Dict[str, Any]:
        """Drive the socket to its final event and return it."""
        receiver = asyncio.create_task(self._receive())
        decoder = asyncio.create_task(self._decode_loop())
        try:
            done, _ = await asyncio.wait({receiver, decoder}, return_when=asyncio.FIRST_COMPLETED)
            if decoder in done:
                decoder.result()  # only a failure ends the decoder early
            receiver.result()
            ended_at = time.perf_counter()
            self._ended = True
            self._wake.set()
            await decoder
        finally:
            for task in (receiver, decoder):
                task.cancel()
        text = self.window.final_from_last_pass()
        if text is None:
            wav, offset, _covered = self.window.snapshot()
            text = self.window.final_text(await self._decode(wav), offset)
        return {
            "type": "final",
            "text": _with_glossary(text),
            "model": self.served_model,
            "host": self.served_host,
            "latency_ms": round((time.perf_counter() - ended_at) * 1000, 1),
            "audio_s": round(self.window.total_seconds, 2),
        }


def _with_glossary(text: str) -> str:
    """The committed transcription glossary applied to the final text, as the
    file endpoint applies it; a broken glossary never fails the stream."""
    try:
        from .transcription_glossary import apply_rules, load_rules

        rules = load_rules()
        return apply_rules(text, tuple(rules)) if rules else text
    except Exception as exc:  # noqa: BLE001 — post-processing must not fail the stream
        logger.warning("⚠️ transcription glossary not applied to the stream: %s", exc)
        return text


def _record(ws: WebSocket, requested: str, session: Optional[StreamSession], status: int,
            latency_ms: float, detail: str, error: str = "") -> None:
    """The stream's one ring entry. A served stream's latency is the final's
    delay after ``end``, the figure a voice loop waits on; a failed one's is the
    time to the failure."""
    OBS.record_request(RequestRecord(
        ts=time.time(), path=STREAM_PATH, model=requested,
        served_model=session.served_model if session else "",
        served_host=session.served_host if session else "",
        backend="whisper", status=status,
        latency_ms=latency_ms,
        client=ws.client.host if ws.client else "",
        error_detail=error[:500], error_class=error_class_for_status(status) if status >= 400 else "",
        detail=detail,
    ))


def _elapsed_ms(started: float) -> float:
    return (time.perf_counter() - started) * 1000


@router.websocket(STREAM_PATH)
async def audio_transcriptions_stream(websocket: WebSocket) -> None:
    """Streaming transcription with partial results (see the module docstring)."""
    from app_web.middleware import authorize_websocket

    from ..server import _hub_get_token  # the parent app's getter, so HTTP and WS agree

    if not await authorize_websocket(websocket, _hub_get_token):
        return
    # security-exempt: authorize_websocket above refuses another site's page or a caller without a ticket
    await websocket.accept()
    started = time.perf_counter()
    params = websocket.query_params
    requested = (params.get("model") or "").strip()[:100]
    client_id = (websocket.headers.get("x-client-id") or "").strip()[:100]
    session: Optional[StreamSession] = None
    try:
        language = _language_code(params.get("language") or "")
        session = StreamSession(websocket, streaming_chain(requested, language), language)
        final = await session.run()
        # Before the send: a caller that hangs up now still keeps the dictation.
        target = dictation_history.save_target(client_id)
        if target is not None:
            dictation_history.forward(target, final["text"], language=language,
                                      duration=final["audio_s"])
        await websocket.send_json(final)
        await websocket.close(code=1000)
        logger.info("ℹ️ stream: %s served %d passes over %.1fs audio, final in %.0f ms (client=%s)",
                    session.served_model, session.passes, final["audio_s"], final["latency_ms"],
                    client_id or "?")
        _record(websocket, requested or "audio_transcribe", session, 200, final["latency_ms"],
                f"client={client_id or '?'} passes={session.passes} audio={final['audio_s']}s")
    except StreamError as exc:
        status, close_code = _ERRORS[exc.code]
        logger.warning("⚠️ stream refused (%s): %s", exc.code, exc.detail)
        try:
            await websocket.send_json({"type": "error", "code": exc.code, "detail": exc.detail})
            await websocket.close(code=close_code)
        except Exception as send_exc:  # noqa: BLE001 — the caller may already be gone
            logger.debug("stream error frame not delivered: %s", type(send_exc).__name__)
        _record(websocket, requested or "audio_transcribe", session, status,
                _elapsed_ms(started), f"client={client_id or '?'}", f"{exc.code}: {exc.detail}")
    except WebSocketDisconnect:
        logger.info("ℹ️ stream: client closed before the final (client=%s)", client_id or "?")
        _record(websocket, requested or "audio_transcribe", session, 499,
                _elapsed_ms(started), f"client={client_id or '?'}", "client closed before the final")

