"""Text-to-speech proxy route (``/v1/audio/speech``).

The speech-synthesis half of the audio proxy; see ``server_audio_asr.py`` for
the transcription/translation half and ``server_audio_common.py`` for the
small handful of helpers both need.

Routes are collected on a module-level :class:`fastapi.APIRouter` and mounted
onto the parent hub app by ``server.py`` via ``include_router``.
"""

from __future__ import annotations

import logging
from typing import Any, Optional, Tuple

from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from src.concurrency.pools import ACTION, run_on

from .. import on_demand as _on_demand
from ..fleet.remote_proxy import remote_auth_headers, remote_base_url
from ..http_client import get_async_client
from ..model_registry import Model
from ..server_common import (
    current_otel_span,
    ensure_backend_ready_or_503,
    set_span_attrs,
    stash_trace_id_on_ctx,
)
from .server_audio_asr import router
from .server_audio_common import _audio_upstream_error, stamp_backend_status

logger = logging.getLogger(__name__)


def _tts_model_for_request(model_name: str) -> Optional[Model]:
    """Pick a TTS backend for a ``/v1/audio/speech`` request.

    Resolve an explicit ``model`` through the registry first — the only path
    that can return a *remote* (``host:`` set) model, e.g. ``model=mac_say``.
    An unresolvable explicit model returns ``None`` rather than silently
    selecting an English backend. Only an omitted model falls back to the
    ``audio_speech`` role (Piper), then the first enabled *local* TTS
    backend — the default role never silently proxies to a remote host.
    Returns ``None`` if no TTS backend is enabled on this host.
    """
    from ..model_registry import local_models
    from ..model_registry import resolve as _resolve_model

    if model_name:
        m = _resolve_model(model_name)
        if m and m.backend == "tts" and m.port:
            return m
        return None

    tts = [m for m in local_models() if m.backend == "tts" and m.port]
    if not tts:
        return None
    for m in tts:
        if "audio_speech" in (m.aliases or []):
            return m
    return tts[0]


def _speech_request_fields(body: bytes) -> Tuple[str, str]:
    """``(model, stream_format)`` from a speech body; blanks when unreadable."""
    import json as _json

    model_name = ""
    stream_format = ""
    try:
        parsed = _json.loads(body or b"{}")
        if isinstance(parsed, dict):
            model_name = str(parsed.get("model") or "")
            stream_format = str(parsed.get("stream_format") or "").strip().lower()
    except Exception:  # noqa: BLE001
        pass
    return model_name, stream_format


def _note_served(ctx: Any, target: Model, status: int) -> None:
    """Stamp the model that answered, and class an error status it returned."""
    if ctx is not None:
        ctx.served_model = target.id
    stamp_backend_status(ctx, target.id, status)


def _passthrough_headers(upstream: Any) -> dict:
    """Upstream response headers minus the hop-by-hop framing ones."""
    return {
        k: v for k, v in upstream.headers.items()
        if k.lower() not in {"content-length", "transfer-encoding", "connection"}
    }


async def _stream_speech(
    upstream_url: str, body: bytes, headers: dict, track: Any, port: int,
    ctx: Any, target: Model,
) -> StreamingResponse:
    """Forward a streaming synth's bytes as they arrive; the response owns ``track``."""
    import httpx as _httpx

    client = get_async_client()
    stream_cm = client.stream("POST", upstream_url, content=body, headers=headers)
    try:
        upstream = await stream_cm.__aenter__()
    except _httpx.HTTPError as exc:
        raise _audio_upstream_error(exc, backend="tts-server", port=port)
    track.detach()
    _note_served(ctx, target, upstream.status_code)

    async def _forward():
        try:
            async for piece in upstream.aiter_bytes():
                yield piece
        finally:
            track.finish()
            await stream_cm.__aexit__(None, None, None)

    return StreamingResponse(
        _forward(),
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type"),
        headers=_passthrough_headers(upstream),
    )


@router.post("/v1/audio/speech")
async def audio_speech(request: Request) -> Response:
    """Proxy text-to-speech requests through the hub so they land in the
    observability ring. The inverse of :func:`server_audio_asr.audio_transcriptions`.

    Body is the OpenAI JSON shape ``{model, input, voice, response_format,
    speed}`` (plus Chatterbox's ``exaggeration`` / ``cfg_weight``). Clients
    may also POST directly to the backend port (:8096 / :8092 / :8093 / :8095) for lower
    overhead, bypassing the hub's capture.
    """
    import httpx as _httpx

    # security-exempt: the observability layer refuses a body over MAX_REQUEST_BYTES before this route runs
    body = await request.body()
    model_name, stream_format = _speech_request_fields(body)

    target = _tts_model_for_request(model_name)
    if target is None:
        if model_name:
            raise HTTPException(
                status_code=400,
                detail=f"unknown or unsupported TTS model: {model_name}",
            )
        raise HTTPException(status_code=503, detail="no TTS backend enabled on this host")
    port = target.port
    remote = remote_base_url(target)

    ctx = getattr(request.state, "obs_ctx", None)
    if ctx is not None:
        ctx.model = model_name
        ctx.backend = "tts"

    span = current_otel_span()
    set_span_attrs(span, "tts_attrs", {
        "gen_ai.system": "tts",
        "gen_ai.operation.name": "audio_speech",
        "gen_ai.request.model": model_name or None,
        "tts.port": int(port),
    })
    stash_trace_id_on_ctx(ctx, span)

    upstream_url = f"{remote}/v1/audio/speech" if remote else f"http://127.0.0.1:{port}/v1/audio/speech"
    headers = {
        k: v for k, v in request.headers.items()
        if k.lower() in {"content-type", "accept"}
    }
    if remote:
        headers.update(remote_auth_headers(target))

    # On-demand lifecycle: a cold ``startup: on_demand`` local TTS
    # backend is spawned here and the request blocks until it answers
    # (distinct 503 on load failure) — same hook as the chat routes. Off the
    # event loop: the readiness poll is a blocking sleep/probe cycle.
    if remote is None:
        await run_on(ACTION, ensure_backend_ready_or_503, target)

    # The in-flight mark covers *every* exit below by default: the
    # ``with`` finishes it on a return or a raise, so a future branch can't
    # forget one and pin the idle-unload window open. Only the streaming
    # branch — whose response outlives this function — opts out, and only
    # after the upstream connection is established.
    with _on_demand.tracking(target, remote) as track:
        # Streaming synth: hold the upstream connection open and forward bytes
        # as they arrive, so time-to-first-audio stays low. The obs middleware
        # still records this entry on response, exactly like the chat-stream path.
        if stream_format == "audio":
            return await _stream_speech(upstream_url, body, headers, track, port, ctx, target)

        try:
            client = get_async_client()
            upstream = await client.post(upstream_url, content=body, headers=headers)
        except _httpx.HTTPError as exc:
            raise _audio_upstream_error(exc, backend="tts-server", port=port)
        _note_served(ctx, target, upstream.status_code)

        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type"),
            headers=_passthrough_headers(upstream),
        )
