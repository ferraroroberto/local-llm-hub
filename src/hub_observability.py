"""In-memory live-ops surface for the hub.

This is **not** the durable telemetry stack — that's the OpenTelemetry +
Langfuse export in :mod:`src.observability`. This module is the
complementary "is the kitchen on fire" pane that lives in-process,
in-memory, and answers "what's happening right now?". Each record here
carries the request's Langfuse ``trace_id`` (stashed by
``stash_trace_id_on_ctx`` in :mod:`src.server_common`) so the live-ops view
cross-links to the durable trace.

Holds:
  * a ring buffer of the last ~200 routed requests
  * a ring buffer of the last ~50 non-2xx responses
  * per-backend counters since hub start (req, err, latencies, tokens)
  * a 5-minute ring of system resource samples for sparklines
  * an asyncio fan-out for SSE subscribers

Every observed call leaves one ring entry and finalises its server span the
same way, whatever the outcome: :class:`ObservatoryMiddleware` is the single
writer of both, so a failure path cannot skip one of them. A failure carries an
*error class* (``backend_down``, ``timeout``, ``upstream_error``, ...) decided
where the failure is raised (:func:`tag_error`) and, failing that, from the
HTTP status.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional

from .async_fanout import AsyncFanout
from .observability import hash_prompts_enabled

logger = logging.getLogger(__name__)

REQUEST_RING_MAX = 200
ERROR_RING_MAX = 50
STATS_RING_MAX = 150  # 150 samples × 2s tick = 5 min

# Error classes: one per condition an operator has to tell apart. The label is
# the message shown when the raw error text may not be kept (hashing on, or no
# text at all).
ERROR_BAD_REQUEST = "bad_request"
ERROR_UNAUTHORIZED = "unauthorized"
ERROR_BACKEND_NOT_LOADED = "backend_not_loaded"
ERROR_BACKEND_DOWN = "backend_down"
ERROR_TIMEOUT = "timeout"
ERROR_UPSTREAM = "upstream_error"
ERROR_CLIENT_DISCONNECT = "client_disconnect"
ERROR_INTERNAL = "internal_error"

_ERROR_LABELS = {
    ERROR_BAD_REQUEST: "bad request",
    ERROR_UNAUTHORIZED: "unauthorized",
    ERROR_BACKEND_NOT_LOADED: "backend not loaded",
    ERROR_BACKEND_DOWN: "backend down",
    ERROR_TIMEOUT: "backend timed out",
    ERROR_UPSTREAM: "upstream error",
    ERROR_CLIENT_DISCONNECT: "client disconnected",
    ERROR_INTERNAL: "internal error",
}

# Raw error text kept in the ring and on the span; long enough for a vendor
# error line, short enough that a CLI's stderr dump stays readable.
ERROR_DETAIL_MAX = 500


class ClassifiedError(RuntimeError):
    """A backend failure that knows its error class.

    Base of the CLI and llama-server wrappers' errors, so the place that sees
    the cause (a ``TimeoutExpired``, a refused socket) names the class once and
    every route that converts the error inherits it.
    """

    def __init__(self, message: str = "", *, error_class: str = ERROR_UPSTREAM) -> None:
        super().__init__(message)
        self.error_class = error_class


def tag_error(exc: BaseException, error_class: str) -> BaseException:
    """Attach ``error_class`` to ``exc`` (usually an ``HTTPException``) and return it."""
    exc.error_class = error_class  # type: ignore[attr-defined]
    return exc


def error_class_of(exc: BaseException, default: str = "") -> str:
    """The class :func:`tag_error` or :class:`ClassifiedError` gave ``exc``."""
    return str(getattr(exc, "error_class", "") or default)


def error_class_for_status(status: int) -> str:
    """The class of an untagged failure, read from its HTTP status."""
    if status in (401, 403):
        return ERROR_UNAUTHORIZED
    if 400 <= status < 500:
        return ERROR_BAD_REQUEST
    if status == 503:
        return ERROR_BACKEND_NOT_LOADED
    if status == 504:
        return ERROR_TIMEOUT
    if status == 502:
        return ERROR_UPSTREAM
    return ERROR_INTERNAL if status >= 500 else ""


def error_label(error_class: str, status: int) -> str:
    """The message a failure shows when no error text was kept."""
    return f"{_ERROR_LABELS.get(error_class, error_class or 'error')} (HTTP {status})"


def stamp_ctx_failure(ctx: Any, error_class: str, detail: str) -> None:
    """Record why a call failed on its ring context; the first stamp wins.

    ``detail`` is raw exception text, which can echo the prompt or a vendor
    body (a llama-server error page, a CLI's stderr). With
    ``OTEL_HASH_PROMPTS`` on it is dropped, the same rule the prompt payload
    follows, and the ring shows the class label instead. A route that writes
    its own already-safe text onto the context keeps it.
    """
    if ctx is None:
        return
    if not ctx.error_class:
        ctx.error_class = error_class
    if not ctx.error_detail and not hash_prompts_enabled():
        ctx.error_detail = (detail or "")[:ERROR_DETAIL_MAX]


@dataclass
class RequestRecord:
    ts: float                 # wall-clock epoch seconds
    path: str                 # e.g. "/v1/messages"
    model: str = ""           # request model alias the client sent (what was *asked* for)
    # Registry id of the model that served the request. On the chat routes it
    # is the resolved row (there is no failover chain, so that row answers or
    # fails); on the audio routes it is written only once a chain member has
    # answered, so a role alias (``audio_transcribe``) shows which member
    # served. Empty when nothing resolved it, never a guess.
    served_model: str = ""
    # Host id that actually served the request — the missing dimension behind
    # the earlier false pass: a `model=whisper` answered 200 by a host with no
    # whisper bound was a legitimate remote hop to whisper's owner, and the
    # record had no field that said so (``client`` is the *caller*, not the
    # server). Set on the audio paths: the active host for a locally-served
    # request, the owning host for a remote-proxy hop, and whatever the peer
    # hub reports when it answers with its own ``X-Hub-Served-Host``. Empty
    # when nothing resolved it.
    served_host: str = ""
    backend: str = ""         # "claude" | "gemini" | "openai" | "whisper" | ""
    status: int = 0           # HTTP status of the response
    latency_ms: float = 0.0
    in_tok: int = 0
    out_tok: int = 0
    cache_read_tok: int = 0
    cache_write_tok: int = 0
    stop_reason: str = ""
    client: str = ""          # client IP (best-effort)
    error_detail: str = ""    # filled on failure (status >= 400, or a stream that broke)
    error_class: str = ""     # ERROR_* class, empty on success
    trace_id: str = ""        # Langfuse trace id (set per routed request)
    # Free-form, route-specific one-liner for a dimension no other field
    # carries — e.g. "3 questions" on /v1/systemone. Never payload
    # content: the ring is not subject to OTEL_HASH_PROMPTS.
    detail: str = ""


@dataclass
class BackendCounters:
    requests: int = 0
    errors: int = 0
    in_tok: int = 0
    out_tok: int = 0
    latencies_ms: List[float] = field(default_factory=list)


@dataclass
class StatSample:
    ts: float
    ram_percent: float
    cpu_percent: float = 0.0
    gpu0_vram_percent: Optional[float] = None
    gpu0_util_percent: Optional[float] = None


class ObservabilityCtx:
    """Per-request scratch space stashed on ``request.state.obs_ctx``.

    The middleware creates one of these; the route handler enriches it
    with model + token counts; the middleware finalises and pushes to
    the ring on response.
    """

    __slots__ = (
        "start_ns",
        "model",
        "served_model",
        "served_host",
        "backend",
        "in_tok",
        "out_tok",
        "cache_read_tok",
        "cache_write_tok",
        "stop_reason",
        "error_detail",
        "error_class",
        "trace_id",
        "detail",
    )

    def __init__(self) -> None:
        self.start_ns: int = time.monotonic_ns()
        self.model: str = ""
        self.served_model: str = ""
        self.served_host: str = ""
        self.backend: str = ""
        self.in_tok: int = 0
        self.out_tok: int = 0
        self.cache_read_tok: int = 0
        self.cache_write_tok: int = 0
        self.stop_reason: str = ""
        self.error_detail: str = ""
        self.error_class: str = ""
        self.trace_id: str = ""
        self.detail: str = ""


class Observatory:
    """Singleton holder for ring buffers, counters, and SSE subscribers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: Deque[RequestRecord] = deque(maxlen=REQUEST_RING_MAX)
        self._errors: Deque[RequestRecord] = deque(maxlen=ERROR_RING_MAX)
        self._counters: Dict[str, BackendCounters] = {}
        self._stats: Deque[StatSample] = deque(maxlen=STATS_RING_MAX)
        self._pubsub: AsyncFanout[RequestRecord] = AsyncFanout(maxsize=200)
        self._started_at = time.time()

    # ----------------------------------------------------------- writes
    def record_request(self, rec: RequestRecord) -> None:
        with self._lock:
            self._requests.append(rec)
            failed = rec.status >= 400 or bool(rec.error_class or rec.error_detail)
            if failed:
                self._errors.append(rec)
            # Count against the model that *served*: a role-addressed audio
            # request would otherwise pile every call onto the alias
            # ("audio_transcribe") and hide which backend actually carried the
            # traffic. ``served_model`` is only ever set once a
            # model has really answered, so a request nothing served (a strict
            # rejection, or a chain where every candidate was down) falls back
            # to the requested name and is never charged to a model that never
            # ran.
            key = rec.served_model or rec.model or rec.backend or "unknown"
            c = self._counters.setdefault(key, BackendCounters())
            c.requests += 1
            if failed:
                c.errors += 1
            c.in_tok += rec.in_tok
            c.out_tok += rec.out_tok
            c.latencies_ms.append(rec.latency_ms)
            # Bound the latency vector so memory doesn't grow unbounded;
            # only the most-recent 1000 samples per backend feed p50/p95.
            if len(c.latencies_ms) > 1000:
                c.latencies_ms = c.latencies_ms[-1000:]
        self._pubsub.push(rec)

    def record_stat(self, sample: StatSample) -> None:
        with self._lock:
            self._stats.append(sample)

    # ------------------------------------------------------------ reads
    def recent_requests(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self._requests)[-limit:]
        return [_rec_to_dict(r) for r in reversed(items)]

    def recent_errors(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self._errors)[-limit:]
        return [_rec_to_dict(r) for r in reversed(items)]

    def overall_p50_ms(self) -> Optional[float]:
        """Median latency over every backend's retained samples since hub
        start (the Hub glance's one latency figure); ``None`` before
        the first request so a caller never shows a made-up zero."""
        with self._lock:
            samples = [v for c in self._counters.values() for v in c.latencies_ms]
        return round(_percentile(samples, 50.0), 1) if samples else None

    def counters_snapshot(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = []
            for key, c in sorted(self._counters.items()):
                p50 = _percentile(c.latencies_ms, 50.0)
                p95 = _percentile(c.latencies_ms, 95.0)
                rows.append(
                    {
                        "key": key,
                        "requests": c.requests,
                        "errors": c.errors,
                        "p50_ms": round(p50, 1),
                        "p95_ms": round(p95, 1),
                        "in_tok": c.in_tok,
                        "out_tok": c.out_tok,
                    }
                )
            return rows

    def stats_snapshot(self) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self._stats)
        return [
            {
                "ts": s.ts,
                "ram_percent": s.ram_percent,
                "cpu_percent": s.cpu_percent,
                "gpu0_vram_percent": s.gpu0_vram_percent,
                "gpu0_util_percent": s.gpu0_util_percent,
            }
            for s in items
        ]

    def started_at(self) -> float:
        return self._started_at

    # --------------------------------------------------- SSE fan-out
    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Capture the running event loop so non-async callers can fan
        out without grabbing the loop themselves."""
        self._pubsub.attach_loop(loop)

    def subscribe(self) -> "asyncio.Queue[RequestRecord]":
        return self._pubsub.subscribe()

    def unsubscribe(self, q: "asyncio.Queue[RequestRecord]") -> None:
        self._pubsub.unsubscribe(q)


def _percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = (len(s) - 1) * (pct / 100.0)
    f = int(k)
    c = min(f + 1, len(s) - 1)
    if f == c:
        return s[int(k)]
    d0 = s[f] * (c - k)
    d1 = s[c] * (k - f)
    return d0 + d1


def _rec_to_dict(r: RequestRecord) -> Dict[str, Any]:
    return {
        "ts": r.ts,
        "path": r.path,
        "model": r.model,
        "served_model": r.served_model,
        "served_host": r.served_host,
        "backend": r.backend,
        "status": r.status,
        "latency_ms": round(r.latency_ms, 1),
        "in_tok": r.in_tok,
        "out_tok": r.out_tok,
        "cache_read_tok": r.cache_read_tok,
        "cache_write_tok": r.cache_write_tok,
        "stop_reason": r.stop_reason,
        "client": r.client,
        "error_detail": r.error_detail,
        "error_class": r.error_class,
        "trace_id": r.trace_id,
        "detail": r.detail,
    }


# Module-level singleton — imported by both the hub server (the writer)
# and the admin webapp (the reader).
OBS = Observatory()


# ---------------------------------------------------------------- middleware

from starlette.exceptions import HTTPException  # noqa: E402
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402

from src.safe_files.safe_body import limited_body  # noqa: E402

from .server_common import (  # noqa: E402
    current_otel_span,
    safe_span,
    set_span_attrs,
    stash_trace_id_on_ctx,
)

#: The largest request a model route takes, an uploaded recording included. Checked here, before any route
#: reads the body, so one oversized request cannot fill the memory every model call shares.
MAX_REQUEST_BYTES = 512 * 1024 * 1024

OBSERVABLE_PATHS = (
    "/v1/messages",
    "/v1/chat/completions",
    "/v1/images/generations",
    "/v1/images/edits",
    "/v1/audio/transcriptions",
    "/v1/audio/translations",
    "/v1/audio/speech",
    "/v1/systemone",
)


def stamp_failure(request: Request, error_class: str, detail: str) -> None:
    """:func:`stamp_ctx_failure` on the request's context.

    Called by the app's exception handlers, the one place every
    ``HTTPException`` and body-validation error becomes a response, so the
    ring keeps the reason as well as the status. A no-op off the observed
    paths, which carry no context.
    """
    stamp_ctx_failure(getattr(request.state, "obs_ctx", None), error_class, detail)


async def _peek_model(request: Request) -> str:
    """The JSON body's ``model``, read without consuming the request.

    The bytes are kept where Starlette's own ``body()`` keeps them, so the
    route reads them again; a multipart body never parses and the audio route
    stamps its own model instead. A body over ``MAX_REQUEST_BYTES`` raises 413.
    """
    try:
        body_bytes = request._body = await limited_body(request, MAX_REQUEST_BYTES)
        if body_bytes:
            doc = json.loads(body_bytes)
            if isinstance(doc, dict):
                return str(doc.get("model") or "")
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 - best-effort peek
        pass
    return ""


def _finalise_span(span: Any, ctx: ObservabilityCtx, status: int) -> None:
    """Write the call's outcome onto its server span (the Langfuse trace).

    Success and failure take the same path, so a failure that never reached a
    route still names its model, and one that did carries its error class in
    the attributes Langfuse reads for level and status message.
    """
    attrs: Dict[str, Any] = {
        "gen_ai.request.model": ctx.model or None,
        "hub.backend": ctx.backend or None,
    }
    if not ctx.error_class:
        attrs["gen_ai.response.model"] = ctx.served_model or None
        set_span_attrs(span, "request_outcome", attrs)
        return
    attrs.update({
        "hub.error.class": ctx.error_class,
        "error.type": ctx.error_class,
        "hub.error.message": ctx.error_detail,
        "hub.response.status": status,
        "langfuse.observation.level": "ERROR",
        "langfuse.observation.status_message": ctx.error_detail,
    })
    set_span_attrs(span, "request_outcome", attrs)
    if span is not None and hasattr(span, "set_status"):
        with safe_span("request_status"):
            from opentelemetry.trace import Status, StatusCode

            span.set_status(Status(StatusCode.ERROR, ctx.error_detail))


class ObservatoryMiddleware(BaseHTTPMiddleware):
    """Stash an :class:`ObservabilityCtx` for routed requests, record on response.

    Only acts on the model-call routes; model listing and the admin sub-app
    are noise in the request ring. Sits outside the bearer gate so a rejected
    caller is recorded too, and inside the OTel server span, which it
    finalises alongside the ring entry.
    """

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if not any(path.startswith(p) for p in OBSERVABLE_PATHS):
            return await call_next(request)

        ctx = ObservabilityCtx()
        request.state.obs_ctx = ctx
        client = request.client.host if request.client else ""
        # Linked before anything can fail, so a request rejected ahead of its
        # route still carries the trace id the Activity row deep-links to.
        span = current_otel_span()
        stash_trace_id_on_ctx(ctx, span)

        status = 500
        deferred_record = False

        def _record() -> None:
            if status >= 400 and not ctx.error_class:
                ctx.error_class = error_class_for_status(status)
            if ctx.error_class and not ctx.error_detail:
                ctx.error_detail = error_label(ctx.error_class, status)
            ctx.error_detail = ctx.error_detail[:ERROR_DETAIL_MAX]
            _finalise_span(span, ctx, status)
            OBS.record_request(
                RequestRecord(
                    ts=time.time(),
                    path=path,
                    model=ctx.model,
                    served_model=ctx.served_model,
                    served_host=ctx.served_host,
                    backend=ctx.backend,
                    status=status,
                    latency_ms=(time.monotonic_ns() - ctx.start_ns) / 1e6,
                    in_tok=ctx.in_tok,
                    out_tok=ctx.out_tok,
                    cache_read_tok=ctx.cache_read_tok,
                    cache_write_tok=ctx.cache_write_tok,
                    stop_reason=ctx.stop_reason,
                    client=client,
                    error_detail=ctx.error_detail,
                    error_class=ctx.error_class,
                    trace_id=ctx.trace_id,
                    detail=ctx.detail,
                )
            )

        try:
            try:
                ctx.model = await _peek_model(request)
            except HTTPException as exc:
                status = exc.status_code
                return JSONResponse({"detail": exc.detail}, status_code=status)
            response = await call_next(request)
            status = response.status_code
            content_type = response.headers.get("content-type", "")
            if content_type.startswith("text/event-stream"):
                # ``call_next`` returns as soon as a StreamingResponse starts,
                # before its body iterator has run. Defer the ring write until
                # that iterator closes so stream-populated usage, stop reason,
                # latency, and errors are not permanently recorded as zero.
                response.body_iterator = _observed_body(
                    response.body_iterator, ctx, _record
                )
                deferred_record = True
            return response
        except Exception as exc:  # noqa: BLE001 - record, then re-raise
            stamp_failure(request, error_class_of(exc, ERROR_INTERNAL),
                          f"{type(exc).__name__}: {exc}")
            raise
        finally:
            if not deferred_record:
                _record()


async def _observed_body(body: Any, ctx: ObservabilityCtx, record: Any):
    """Relay a stream's chunks, then record it, however the stream ended.

    The status line is already sent, so a break shows as an error class on a
    200: a client that went away, or an exception the route did not turn into
    an in-band error event.
    """
    try:
        async for chunk in body:
            yield chunk
    except (asyncio.CancelledError, GeneratorExit):
        stamp_ctx_failure(ctx, ERROR_CLIENT_DISCONNECT, "client disconnected mid-stream")
        raise
    except Exception as exc:  # noqa: BLE001 - record, then re-raise
        stamp_ctx_failure(ctx, error_class_of(exc, ERROR_INTERNAL), f"{type(exc).__name__}: {exc}")
        raise
    finally:
        record()
