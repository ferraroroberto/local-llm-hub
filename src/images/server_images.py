"""Image generation + edit routes (OpenAI ``/v1/images/*`` shape).

Split out of ``server.py`` so the routing/chat core stays readable. Both routes
guard on a row flagged ``image_gen`` and 400 everything else.

Two image backends exist, and ``/v1/images/generations`` dispatches on
``model.backend``:

* ``gemini`` — Google's Imagen, driven through the Antigravity CLI's agentic
  tool harness (there is no Nano Banana picker model). A
  subscription path with no local process.
* ``comfyui`` — a local FLUX model on this host's own GPU. An ordinary
  ``models.yaml`` backend process, so it goes through the on-demand lifecycle:
  the first request spawns ComfyUI and waits for it, and the idle
  watchdog unloads it again.

``/v1/images/edits`` stays **gemini-only** — editing on the ComfyUI path needs a
different workflow graph (img2img/inpaint) and is deliberately out of scope.

The routes are collected on a module-level :class:`fastapi.APIRouter` and
mounted onto the parent hub app by ``server.py`` via ``include_router``.
"""

from __future__ import annotations

import base64
import logging
import tempfile
import time
from pathlib import Path, PurePath
from typing import Optional, Tuple

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from src.concurrency.pools import MEDIA, run_on
from src.safe_files.safe_redact import redact

from .. import on_demand
from ..fleet.remote_proxy import remote_base_url
from ..gemini_cli import GeminiCLIError, call_gemini_image
from ..model_registry import Model
from ..observability import set_genai_request_attrs
from ..server_common import (
    client_id_from,
    current_otel_span,
    record_route_metrics,
    resolve_model_or_400,
    stash_trace_id_on_ctx,
)
from .comfyui_client import (
    ComfyUIBackendWedged,
    ComfyUIError,
    ModelSpec,
    checkpoint_name_for,
    generate_image,
)
from .image_sizes import DEFAULT_SIZE, ImageSizeError, parse_size

logger = logging.getLogger(__name__)

router = APIRouter()

# Backends that can serve POST /v1/images/generations.
IMAGE_BACKENDS = ("gemini", "comfyui")


def _generate_via_comfyui(
    model: Model, prompt: str, width: int, height: int, refine: bool,
) -> dict:
    """Run one generation on the local ComfyUI backend, loading it if cold.

    ``ensure_ready`` spawns the process and blocks until it answers — safe here
    because FastAPI runs this ``def`` route in a worker thread. The tracking
    context keeps the idle watchdog from unloading the backend mid-generation,
    which matters more than usual here: a cold load plus a 20-step sample can
    outlast a short idle window on its own.
    """
    if remote_base_url(model) is not None:
        # Owned by another host. Unlike the chat paths there is no image proxy,
        # so say so precisely instead of failing later on a dead loopback port.
        raise HTTPException(
            status_code=503,
            detail=(
                f"model {model.id!r} is owned by host {model.host!r} and image "
                "generation is not proxied between hubs — call that host's hub "
                "directly."
            ),
        )
    try:
        on_demand.ensure_ready(model)
    except on_demand.OnDemandNotReady as e:
        raise HTTPException(status_code=503, detail=redact(e))

    with on_demand.tracking(model):
        try:
            return generate_image(
                prompt,
                base_url=f"http://127.0.0.1:{model.port}",
                spec=model_spec_for(model),
                width=width,
                height=height,
                refine=refine,
            )
        except ComfyUIBackendWedged as exc:
            raise ComfyUIBackendWedged(
                f"{exc}; {_stop_wedged_backend(model)}"
            ) from exc


def _stop_wedged_backend(model: Model) -> str:
    """Stop a backend whose CUDA context died so the next request cold-loads it.

    A wedged ComfyUI still answers HTTP and fails each prompt in well under a
    second, so ``ensure_ready`` sees a healthy process and never replaces it;
    only stopping it lets the on-demand lifecycle spawn a clean one. Returns a
    clause for the caller's error message saying what happened to the process.
    """
    from ..process import backend_process as bp

    outcome = bp.stop(model.id)
    if outcome.ok:
        logger.warning(
            "comfyui: %s hit a fatal CUDA error and was stopped; the next "
            "request reloads it", model.id,
        )
        return f"{model.id!r} was stopped and the next request reloads it"
    logger.error("comfyui: could not stop wedged %s: %s", model.id, outcome.detail)
    return f"stopping {model.id!r} failed ({outcome.detail}) — restart it from the Models tab"


def model_spec_for(model: Model) -> ModelSpec:
    """Translate a ``models.yaml`` row into the client's workflow spec.

    ComfyUI resolves weights by bare filename inside its own search path, while
    the registry stores repo-relative paths so the downloader and the install
    check know where files belong — so every name is basenamed here. This is
    the one place the two spellings meet.
    """
    workflow = model.workflow or "flux1"
    if workflow == "flux1":
        return ModelSpec(workflow="flux1",
                         ckpt_name=checkpoint_name_for(model.model_path))

    by_role = {w.get("role"): w.get("path") for w in (model.extra_weights or [])}
    return ModelSpec(
        workflow=workflow,
        unet_name=checkpoint_name_for(model.model_path),
        clip_name=checkpoint_name_for(by_role.get("text_encoder")),
        vae_name=checkpoint_name_for(by_role.get("vae")),
        steps=model.image_steps,
        guidance=model.image_guidance,
    )


class ImagesGenerationRequest(BaseModel):
    model: str
    prompt: str
    n: int = 1
    response_format: str = "b64_json"
    # Preset name ("4k") or "WIDTHxHEIGHT". Honoured by comfyui rows;
    # accepted and ignored by gemini, where Imagen controls its own dimensions
    # — deliberately not a 400, because OpenAI clients send `size` routinely
    # and rejecting it would break every existing caller.
    size: str = DEFAULT_SIZE
    # Second low-denoise pass over an upscaled image. Only meaningful for
    # sizes above the native ceiling; a no-op otherwise.
    refine: bool = False


def _validated_image_size(
    req: ImagesGenerationRequest, model: Model,
) -> Tuple[Optional[int], Optional[int]]:
    """400 on a request the hub cannot serve; else the size a local backend gets."""
    if not (model.backend in IMAGE_BACKENDS and model.image_gen):
        raise HTTPException(
            status_code=400,
            detail=(
                f"model {req.model!r} ({model.display_name}) is not an "
                "image-generation model. Use 'gemini_image' (Imagen) or "
                "'flux1_local' (local FLUX) instead."
            ),
        )
    if req.n != 1:
        raise HTTPException(
            status_code=400,
            detail="only n=1 is supported for image generation",
        )
    if req.response_format != "b64_json":
        raise HTTPException(
            status_code=400,
            detail="only response_format='b64_json' is supported",
        )
    # Validate `size` only on a backend that honours it. Validating a field we
    # then ignore would be user-hostile in a specific way: an Imagen request
    # for "1920x1080" would be rejected with a message about FLUX's 16-pixel
    # grid, for a constraint that does not apply to the model being called.
    # Imagen ignores the field completely, so it ignores malformed values too.
    width = height = None
    if model.backend == "comfyui":
        try:
            width, height = parse_size(req.size)
        except ImageSizeError as e:
            raise HTTPException(status_code=400, detail=str(e))
    return width, height


@router.post("/v1/images/generations")
def images_generations(req: ImagesGenerationRequest, request: Request) -> JSONResponse:
    """Generate an image and return it OpenAI-shape (``data[].b64_json``).

    Routes to any row flagged ``image_gen`` on an image-capable backend —
    ``gemini`` (Imagen, subscription) or ``comfyui`` (FLUX, local GPU). Every
    other backend is text/audio-only and 400s. The call lands in the
    observability ring like other hub traffic.
    """
    model = resolve_model_or_400(req.model)
    width, height = _validated_image_size(req, model)

    ctx = getattr(request.state, "obs_ctx", None)
    if ctx is not None:
        ctx.backend = model.backend
    logger.info("/v1/images/generations model=%s", req.model)

    client_id = client_id_from(request)
    span = current_otel_span()
    set_genai_request_attrs(
        span,
        model=req.model,
        backend=model.backend,
        operation="image_generation",
        client_id=client_id,
    )
    stash_trace_id_on_ctx(ctx, span)

    start_ns = time.monotonic_ns()
    try:
        if model.backend == "comfyui":
            out = _generate_via_comfyui(model, req.prompt, width, height, req.refine)
        else:
            # Imagen sizes its own output and ignores pixel hints, so req.size
            # is deliberately not forwarded here (docs/audio/image-generation.md).
            out = call_gemini_image(req.prompt)
    except ComfyUIBackendWedged as e:
        # 503, not 502: the backend is down until it reloads, which is a
        # different condition from a generation that failed on a healthy one.
        record_route_metrics(
            start_ns,
            model=req.model, backend=model.backend,
            route="/v1/images/generations", client_id=client_id,
            error_type="comfyui_backend_wedged",
        )
        raise HTTPException(status_code=503, detail=redact(e))
    except (GeminiCLIError, ComfyUIError) as e:
        record_route_metrics(
            start_ns,
            model=req.model, backend=model.backend,
            route="/v1/images/generations", client_id=client_id,
            error_type=("comfyui_error" if isinstance(e, ComfyUIError)
                        else "gemini_cli_error"),
        )
        raise HTTPException(status_code=502, detail=redact(e))
    except HTTPException as e:
        # _generate_via_comfyui's own 503s (remote-owned row, backend never
        # became ready) — record them before they propagate so a failed
        # on-demand load is visible in the ring rather than silently absent.
        record_route_metrics(
            start_ns,
            model=req.model, backend=model.backend,
            route="/v1/images/generations", client_id=client_id,
            error_type=f"http_{e.status_code}",
        )
        raise

    b64 = base64.b64encode(out["image_bytes"]).decode("ascii")
    record_route_metrics(
        start_ns,
        model=req.model, backend=model.backend,
        route="/v1/images/generations", client_id=client_id,
    )
    logger.info(
        "<- image bytes=%d media=%s backend=%s",
        len(out["image_bytes"]), out["media_type"], model.backend,
    )
    body = {
        "created": int(time.time()),
        "data": [{"b64_json": b64}],
    }
    # Non-OpenAI extension: the size actually produced. Present only when the
    # backend knows it — Imagen picks its own dimensions and does not report
    # them, and guessing would be worse than omitting the field.
    if out.get("width") and out.get("height"):
        body["size"] = f"{out['width']}x{out['height']}"
    return JSONResponse(body)


@router.post("/v1/images/edits")
async def images_edits(
    request: Request,
    image: UploadFile = File(...),
    prompt: str = Form(...),
    model: str = Form("gemini_image"),
    response_format: str = Form("b64_json"),
    n: int = Form(1),
) -> JSONResponse:
    """Edit an uploaded image (OpenAI ``/v1/images/edits`` shape, multipart).

    Routes to `agy`'s image path with the upload as a reference; the model
    edits it and the hub returns the result OpenAI-shape (``data[].b64_json``).
    Editing is agentic and procedural (`agy` often scripts the edit), so it is
    slower and best-effort. Same backend guard as generations.
    """
    resolved = resolve_model_or_400(model)
    if not (resolved.backend == "gemini" and resolved.image_gen):
        # Two distinct conditions, two distinct messages: a text model here is
        # a category error, whereas an image model on a non-gemini backend is
        # simply an unimplemented capability (edits are only implemented for gemini).
        if resolved.image_gen:
            detail = (
                f"model {model!r} ({resolved.display_name}) can generate images "
                "but not edit them — editing is only implemented on the gemini "
                "backend. Use 'gemini_image' for edits."
            )
        else:
            detail = (
                f"model {model!r} ({resolved.display_name}) is not an "
                "image-generation model. Use 'gemini_image' instead."
            )
        raise HTTPException(status_code=400, detail=detail)
    if n != 1:
        raise HTTPException(status_code=400, detail="only n=1 is supported")
    if response_format != "b64_json":
        raise HTTPException(
            status_code=400,
            detail="only response_format='b64_json' is supported",
        )

    # security-exempt: the observability layer refuses a body over MAX_REQUEST_BYTES before this route runs
    raw = await image.read()
    if not raw:
        raise HTTPException(status_code=400, detail="empty image upload")

    ctx = getattr(request.state, "obs_ctx", None)
    if ctx is not None:
        ctx.model = model
        ctx.backend = resolved.backend
    logger.info("/v1/images/edits model=%s bytes=%d", model, len(raw))

    client_id = client_id_from(request)
    span = current_otel_span()
    set_genai_request_attrs(
        span, model=model, backend=resolved.backend,
        operation="image_edit", client_id=client_id,
    )
    stash_trace_id_on_ctx(ctx, span)

    # PurePath: only the extension of the client's file name is read; it never names a file this process opens.
    suffix = PurePath(image.filename or "input.png").suffix or ".png"
    start_ns = time.monotonic_ns()
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tf:
            tf.write(raw)
            tmp_path = Path(tf.name)
        try:
            out = await run_on(MEDIA, 
                call_gemini_image, prompt, reference_image=tmp_path
            )
        except GeminiCLIError as e:
            record_route_metrics(
                start_ns,
                model=model, backend=resolved.backend,
                route="/v1/images/edits", client_id=client_id,
                error_type="gemini_cli_error",
            )
            raise HTTPException(status_code=502, detail=redact(e))
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass

    b64 = base64.b64encode(out["image_bytes"]).decode("ascii")
    record_route_metrics(
        start_ns,
        model=model, backend=resolved.backend,
        route="/v1/images/edits", client_id=client_id,
    )
    logger.info(
        "<- edited image bytes=%d media=%s", len(out["image_bytes"]),
        out["media_type"],
    )
    return JSONResponse({
        "created": int(time.time()),
        "data": [{"b64_json": b64}],
    })
