"""Playground tab API — model dropdown + send (proxies in-process to /v1/messages).

Also the Decision card: TypeSafe Jev evaluations proxied to the hub's
own ``/v1/systemone``.
"""

from __future__ import annotations

import base64
import json
import logging
import mimetypes
from typing import Any, Callable, Dict, List, Optional

import httpx
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import Response, StreamingResponse

from src.concurrency.hot_snapshot import HotSnapshot
from src.host_profile import hub_port
from src.http_client import get_async_client
from src.model_reachability import reachability_by_id
from src.model_registry import enabled_models
from src.model_registry import resolve as resolve_model
from src.routes import server_systemone
from src.tts_engines import capabilities_for_engine

from ._helpers import IDENTITY_ENCODING

logger = logging.getLogger(__name__)
router = APIRouter()

# Names this feature on the hub's request rows (the hub reads X-Client-Id for attribution).
_CLIENT_ID_HEADERS = {"X-Client-Id": "local-llm-hub/playground-speech"}

# Per-request ceilings (seconds) on the loopback calls into the hub itself. They
# are deliberately generous upper bounds, not measured latencies: the hub (not
# this proxy) owns the real per-backend limits, so the proxy only has to avoid
# cutting off a legitimately slow answer, and a cut-off at one of these means
# raise the constant rather than assume the backend hung.
# Speech: a long text through a slow TTS engine synthesises well past a chat turn.
_SPEECH_TIMEOUT_S = 300.0
# Chat: a long Claude/Gemini CLI reply (cold start + generation) can run for minutes.
_CHAT_TIMEOUT_S = 120.0
# Image edit: editing is procedural-agentic, so it is far slower than a plain generation.
_IMAGE_EDIT_TIMEOUT_S = 900.0
# Image generation: an upscale + refine pass at 4K is the longest job this card
# can start; it must not be cut off by the proxy's own clock.
_IMAGE_GEN_TIMEOUT_S = 1800.0

_IMAGE_MEDIA_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
}


def _upstream_error(exc: Exception) -> HTTPException:
    return HTTPException(status_code=502, detail=f"upstream error: {exc}")


def _upstream_detail(r: httpx.Response) -> str:
    """Readable message from a failed loopback answer.

    ``/v1/messages`` answers errors in the Anthropic envelope; the audio and
    image endpoints use FastAPI's ``{"detail": ...}``; anything else falls back
    to the raw text.
    """
    detail = r.text or f"HTTP {r.status_code}"
    try:
        body = r.json()
    except ValueError:
        return detail[:500]
    if isinstance(body, dict):
        err = body.get("error")
        detail = (
            (err.get("message") if isinstance(err, dict) else None)
            or body.get("detail")
            or detail
        )
    return str(detail)[:500]


async def _loopback_post(
    url: str,
    *,
    describe_error: Callable[[Exception], HTTPException] = _upstream_error,
    **kwargs: Any,
) -> httpx.Response:
    """POST to the hub's own endpoint, mapping transport failures to a 502."""
    try:
        return await get_async_client().post(url, **kwargs)
    except httpx.HTTPError as exc:
        raise describe_error(exc) from exc


@router.get("/api/playground/models")
async def playground_models() -> Dict[str, Any]:
    """List every enabled model that can answer chat-style requests.

    Whisper rows are excluded — they're ASR-only and don't speak the
    /v1/messages shape.
    """
    rows: List[Dict[str, Any]] = []
    for m in enabled_models():
        if m.backend == "whisper":
            continue
        # Image-generation rows don't speak the chat shape — they're served
        # by the dedicated image card, not the chat dropdown.
        if getattr(m, "image_gen", False):
            continue
        rows.append(
            {
                "id": m.id,
                "display_name": m.display_name,
                "backend": m.backend,
                "aliases": list(m.aliases or []),
                "image_capable": m.backend in ("claude", "gemini"),
            }
        )
    return {"models": rows}


# Per-backend capability + expectation copy for the image card. The
# card used to say nothing about what a model is or what it costs, so picking
# one was guesswork and a 40 s wait looked like a hang. Keyed by backend
# because that — not the model id — is what determines the capabilities.
_IMAGE_BACKEND_INFO = {
    "gemini": {
        "where": "Google (subscription)",
        "supports_size": False,
        "supports_edit": True,
        "note": "Imagen picks its own dimensions — steer aspect ratio from the "
                "prompt. Seconds per image. Can also edit an uploaded image.",
    },
    "comfyui": {
        "where": "local GPU",
        "supports_size": True,
        "supports_edit": False,
        "note": "Runs entirely on this machine. Sizes are honoured exactly. "
                "First image after an idle period loads the model. "
                "Generation only — no editing.",
    },
}

# Per-model cost, measured on tower at 1024x1024. Keyed by id
# because the local rows differ by ~3x in speed and in *which* prompts they
# get right (the counts they miss differ) — a single
# backend-level note would be useless for choosing between them.
_IMAGE_MODEL_NOTES = {
    "flux1_local": "FLUX.1 [dev] — ~43 s warm. The slowest; the only model "
                   "whose 4K refine pass is measured.",
    "flux2_klein": "FLUX.2 [klein] 4B — ~7 s warm, ~19 s from cold. Fastest "
                   "local model and the default; weakest when the prompt "
                   "specifies how many of something.",
    "flux3_klein": "FLUX 3 Image Klein — ~10 s warm. Best at exact counts and "
                   "fine detail of the local models; non-commercial licence.",
}


@router.get("/api/playground/image_models")
async def playground_image_models() -> Dict[str, Any]:
    """Image-generation models plus the size presets, for the image card.

    Returns the presets alongside the models so the dropdown and the API
    validator cannot drift — ``src.images.image_sizes`` is the single source and the
    UI never hardcodes a dimension.
    """
    from src.images.image_sizes import DEFAULT_SIZE, preset_payload

    rows: List[Dict[str, Any]] = []
    for m in enabled_models():
        if getattr(m, "image_gen", False):
            info = _IMAGE_BACKEND_INFO.get(m.backend, {})
            per_model = _IMAGE_MODEL_NOTES.get(m.id, "")
            rows.append(
                {
                    "id": m.id,
                    "display_name": m.display_name,
                    "backend": m.backend,
                    "aliases": list(m.aliases or []),
                    "where": info.get("where", m.backend),
                    "supports_size": info.get("supports_size", False),
                    "supports_edit": info.get("supports_edit", False),
                    "note": " ".join(x for x in (per_model, info.get("note", "")) if x),
                }
            )
    # Local-first, then cheapest: the default selection should cost nothing,
    # honour the controls this card exposes, and be the quickest local model —
    # klein is ~3x faster than flux1 at 1024x1024.
    _PREFERENCE = ["flux2_klein", "flux3_klein", "flux1_local"]

    def _rank(row):
        try:
            local_rank = _PREFERENCE.index(row["id"])
        except ValueError:
            local_rank = len(_PREFERENCE)
        return (not row["supports_size"], local_rank, row["id"])

    rows.sort(key=_rank)
    return {
        "models": rows,
        "sizes": preset_payload(),
        "default_size": DEFAULT_SIZE,
    }


async def _probe_tts_reachability() -> Dict[str, bool]:
    return await reachability_by_id([m for m in enabled_models() if m.backend == "tts"])


# A TTS server that is listening but busy can take the whole liveness timeout to
# answer. A read waits this long for the live answer, then serves the last one and
# leaves the probe to finish. A stopped server is not listening, so it reads down
# at once.
_TTS_PROBE_WAIT_S = 0.15
_TTS_REFRESH_AFTER_S = 2.0
# Past this age the last answer is not served and the read waits for the probe.
_TTS_MAX_AGE_S = 60.0
_TTS_REACHABILITY: HotSnapshot[Dict[str, bool]] = HotSnapshot(
    "tts reachability",
    _probe_tts_reachability,
    refresh_after_s=_TTS_REFRESH_AFTER_S,
    max_age_s=_TTS_MAX_AGE_S,
    wait_s=_TTS_PROBE_WAIT_S,
)


@router.get("/api/playground/tts_models")
async def playground_tts_models() -> Dict[str, Any]:
    """List configured TTS backends, runtime state, and UI capabilities."""
    reachable_by_id, _age_s = await _TTS_REACHABILITY.get()
    tts_models = [m for m in enabled_models() if m.backend == "tts"]
    rows: List[Dict[str, Any]] = []
    for m in tts_models:
        rows.append(
            {
                "id": m.id,
                "display_name": m.display_name,
                "engine": m.tts_engine,
                "aliases": list(m.aliases or []),
                "reachable": reachable_by_id.get(m.id, False),
                "capabilities": capabilities_for_engine(m.tts_engine or ""),
            }
        )
    rows.sort(key=lambda row: 0 if "audio_speech" in row.get("aliases", []) else 1)
    return {"models": rows}


@router.post("/api/playground/speak")
async def playground_speak(
    model: str = Form(...),
    input: str = Form(...),
    voice: str = Form(""),
    response_format: str = Form("wav"),
    exaggeration: float = Form(0.5),
    cfg_weight: float = Form(0.5),
    speed: float = Form(1.0),
    stream: bool = Form(False),
) -> Response:
    """Synthesize speech through the hub's own ``/v1/audio/speech`` proxy.

    Same loopback-proxy pattern as :func:`playground_send` — the request
    lands in the observability ring like any external call. Returns the raw
    audio bytes for the SPA's ``<audio>`` player. With ``stream=true`` the
    hub's streaming shape (``stream_format: "audio"``) is forwarded through
    so the SPA can play audio as it synthesizes and time the first chunk.
    """
    target = resolve_model(model)
    if target is None or target.backend != "tts":
        raise HTTPException(status_code=400, detail=f"not a TTS model: {model!r}")
    if not input.strip():
        raise HTTPException(status_code=400, detail="input is empty")

    payload: Dict[str, Any] = {
        "model": target.display_name,
        "input": input,
        "voice": voice,
        "response_format": response_format,
        "exaggeration": exaggeration,
        "cfg_weight": cfg_weight,
        "speed": speed,
    }
    if stream:
        payload["stream_format"] = "audio"
    url = f"http://127.0.0.1:{hub_port()}/v1/audio/speech"

    if stream:
        client = get_async_client()
        stream_cm = client.stream(
            "POST", url, json=payload, headers=_CLIENT_ID_HEADERS, timeout=_SPEECH_TIMEOUT_S
        )
        try:
            upstream = await stream_cm.__aenter__()
        except httpx.HTTPError as exc:
            raise _upstream_error(exc) from exc
        if not upstream.is_success:
            await upstream.aread()
            status = upstream.status_code
            detail = _upstream_detail(upstream)
            await stream_cm.__aexit__(None, None, None)
            raise HTTPException(status_code=status, detail=detail)

        async def _forward():
            try:
                async for piece in upstream.aiter_bytes():
                    yield piece
            finally:
                await stream_cm.__aexit__(None, None, None)

        out_headers = dict(IDENTITY_ENCODING)
        sr = upstream.headers.get("x-sample-rate")
        if sr:
            out_headers["X-Sample-Rate"] = sr
        return StreamingResponse(
            _forward(),
            media_type=upstream.headers.get("content-type", "audio/wav"),
            headers=out_headers,
        )

    r = await _loopback_post(url, json=payload, timeout=_SPEECH_TIMEOUT_S)
    if not r.is_success:
        raise HTTPException(status_code=r.status_code, detail=_upstream_detail(r))
    return Response(
        content=r.content,
        media_type=r.headers.get("content-type", "audio/wav"),
        headers=IDENTITY_ENCODING,
    )


@router.post("/api/playground/send")
async def playground_send(
    model: str = Form(...),
    prompt: str = Form(...),
    max_tokens: int = Form(512),
    system: Optional[str] = Form(None),
    attachment: Optional[UploadFile] = File(None),
) -> Dict[str, Any]:
    """Send a single-turn prompt through the hub. Returns text + usage.

    We proxy through the hub's *own* ``/v1/messages`` endpoint over
    loopback so the routing/observability path is identical to a real
    external call — the playground gets recorded in the live request
    ring like any other request, which is exactly what an operator wants
    when sanity-checking a new backend.
    """
    target = resolve_model(model)
    if target is None:
        raise HTTPException(status_code=400, detail=f"unknown model {model!r}")

    content: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
    if attachment is not None and attachment.filename:
        raw = await attachment.read()
        suffix = (attachment.filename.rsplit(".", 1)[-1] or "").lower()
        b64 = base64.b64encode(raw).decode("ascii")
        if suffix in _IMAGE_MEDIA_TYPES:
            # Images route through the dedicated image block.
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": _IMAGE_MEDIA_TYPES[suffix],
                        "data": b64,
                    },
                }
            )
        else:
            # Everything else (PDF, JSON, CSV, code, …) is a document
            # block; the CLI attaches it as an @file the model can read.
            media = (
                mimetypes.guess_type(attachment.filename)[0]
                or attachment.content_type
                or "application/octet-stream"
            )
            content.append(
                {
                    "type": "document",
                    "source": {"type": "base64", "media_type": media, "data": b64},
                }
            )

    payload: Dict[str, Any] = {
        "model": target.display_name,
        "max_tokens": int(max_tokens),
        "messages": [{"role": "user", "content": content}],
    }
    if system:
        payload["system"] = system

    url = f"http://127.0.0.1:{hub_port()}/v1/messages"
    r = await _loopback_post(url, json=payload, timeout=_CHAT_TIMEOUT_S)
    if not r.is_success:
        raise HTTPException(status_code=r.status_code, detail=_upstream_detail(r))
    body: Dict[str, Any] = {}
    try:
        body = r.json()
    except Exception:  # noqa: BLE001
        body = {}

    text = ""
    blocks = body.get("content") if isinstance(body, dict) else None
    if isinstance(blocks, list):
        text = "\n".join(
            (b.get("text") or "") for b in blocks
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return {
        "text": text,
        "stop_reason": body.get("stop_reason"),
        "usage": body.get("usage") or {},
    }


@router.get("/api/playground/systemone_info")
async def playground_systemone_info() -> Dict[str, Any]:
    """Aliases + key state for the Decision card. Never the key itself."""
    return {
        "models": list(server_systemone.MODEL_ALIASES),
        "key_configured": server_systemone.key_configured(),
        "vendor_url": server_systemone.TYPESAFE_URL,
    }


def _systemone_error_detail(r: Any) -> str:
    """Readable message from a failed ``/v1/systemone`` answer.

    Hub-originated failures carry ``{detail, hub_error}``; vendor bodies pass
    through unchanged, so their shape is not ours to assume — fall back to the
    raw text rather than guessing a field.
    """
    try:
        body = r.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and body.get("hub_error"):
        return f"{body.get('detail')} ({body['hub_error']})"
    if isinstance(body, dict) and isinstance(body.get("detail"), str):
        return body["detail"]
    if body is not None:
        return json.dumps(body)[:500]
    return (r.text or f"HTTP {r.status_code}")[:500]


@router.post("/api/playground/systemone")
async def playground_systemone(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Run one Jev evaluation from the Decision card.

    Proxies through the hub's *own* ``/v1/systemone`` over loopback, exactly
    like the chat card does with ``/v1/messages``, so a Playground evaluation
    lands in the request ring and Langfuse like any external call. Only shape
    is checked here — the vendor's 422 is the authoritative validator.
    """
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    state_value = payload.get("state")
    if state_value in (None, "", [], {}):
        raise HTTPException(status_code=400, detail="state is empty")
    questions = payload.get("questions")
    if not isinstance(questions, dict) or not questions:
        raise HTTPException(status_code=400, detail="questions must be a non-empty JSON object")
    model = str(payload.get("model") or server_systemone.MODEL_ALIASES[0])

    url = f"http://127.0.0.1:{hub_port()}{server_systemone.ROUTE}"
    body = {"model": model, "state": state_value, "questions": questions}
    r = await _loopback_post(
        url,
        json=body,
        timeout=server_systemone.TIMEOUT_S + 5,
        describe_error=lambda exc: HTTPException(
            status_code=502, detail=f"hub loopback error: {type(exc).__name__}"),
    )
    if not r.is_success:
        detail = _systemone_error_detail(r)
        if r.status_code == 401:
            # A 401 here is TypeSafe rejecting the *vendor* key. Relayed as-is,
            # the admin SPA would read it as its own session expiring and pop
            # the login overlay — so it travels as a 502 naming the real cause.
            raise HTTPException(status_code=502, detail=f"TypeSafe rejected the API key (401): {detail}")
        raise HTTPException(status_code=r.status_code, detail=detail)
    try:
        answer = r.json()
    except ValueError:
        raise HTTPException(status_code=502, detail="TypeSafe returned a non-JSON answer")
    return answer if isinstance(answer, dict) else {"answer": answer}


@router.post("/api/playground/generate_image")
async def playground_generate_image(
    model: str = Form("gemini_image"),
    prompt: str = Form(...),
    image: Optional[UploadFile] = File(None),
    size: Optional[str] = Form(None),
    refine: bool = Form(False),
) -> Response:
    """Generate (or edit) an image through the hub's own image endpoints.

    Same loopback-proxy pattern as :func:`playground_send`: with no upload it
    POSTs ``/v1/images/generations`` (text→image); with an upload it POSTs
    ``/v1/images/edits`` (image+prompt→edited image). Either way the request
    lands in the observability ring. Returns the raw image bytes for the SPA's
    ``<img>`` preview. Editing is slow (procedural-agentic), so the timeout is
    generous.
    """
    target = resolve_model(model)
    if target is None or not getattr(target, "image_gen", False):
        raise HTTPException(
            status_code=400, detail=f"not an image-generation model: {model!r}")
    if not prompt.strip():
        raise HTTPException(status_code=400, detail="prompt is empty")

    base = f"http://127.0.0.1:{hub_port()}"
    if image is not None and image.filename:
        raw = await image.read()
        files = {
            "image": (
                image.filename, raw,
                image.content_type or "application/octet-stream",
            )
        }
        data = {"model": model, "prompt": prompt}
        r = await _loopback_post(
            base + "/v1/images/edits", files=files, data=data,
            timeout=_IMAGE_EDIT_TIMEOUT_S)
    else:
        payload: Dict[str, Any] = {"model": model, "prompt": prompt}
        # Only forward when set, so the hub's own default stays the single
        # place the default size is defined.
        if size:
            payload["size"] = size
        if refine:
            payload["refine"] = True
        r = await _loopback_post(
            base + "/v1/images/generations",
            json=payload,
            timeout=_IMAGE_GEN_TIMEOUT_S,
        )

    if not r.is_success:
        raise HTTPException(status_code=r.status_code, detail=_upstream_detail(r))

    body = r.json()
    b64 = (body.get("data") or [{}])[0].get("b64_json")
    if not b64:
        raise HTTPException(status_code=502, detail="no image in hub response")
    img = base64.b64decode(b64)
    # Sniff the real format — artifacts are usually PNG but can be JPEG.
    from src.gemini_cli import _sniff_image_media_type

    media_type = _sniff_image_media_type(img) or "image/png"
    return Response(content=img, media_type=media_type, headers=IDENTITY_ENCODING)
