"""Models tab API — per-backend tile state + start/stop/force-stop/ping."""

from __future__ import annotations

import asyncio
import functools
import io
import logging
import time
import wave
from typing import Any, Awaitable, Callable, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

from app_web.admin_forward import forward_admin_request
from app_web.upstream_detail import upstream_detail
from src import config_write, on_demand
from src.concurrency.hot_snapshot import HotSnapshot
from src.concurrency.pools import ACTION, HOT_POLL, run_on
from src.fleet import remote_stats
from src.fleet.remote_proxy import remote_auth_headers, remote_base_url
from src.host_profile import all_hosts, get_host
from src.host_profile import resolve as resolve_host
from src.http_client import get_async_client
from src.model_failover import effective_owner
from src.model_reachability import local_reachability
from src.model_registry import (
    SPAWNABLE_BACKENDS,
    Model,
    cpu_resident_map,
    enabled_models,
)
from src.model_registry import (
    resolve as resolve_model,
)
from src.process import backend_process as bp
from src.process.process_supervisor import OutcomeKind, ProcessOutcome
from src.process.server_process import OWNERSHIP_NONE, snapshot_listening_pids
from src.process.serving_state import ServingState
from src.routes import server_systemone

logger = logging.getLogger(__name__)
router = APIRouter()


def _offline_remote_row(m: Model, host_id: str) -> Dict[str, Any]:
    """Fallback row for a remote-owned model when its owning hub couldn't
    be reached — shown as unreachable rather than silently dropped from
    the list (a remote host being offline shouldn't hide the model that
    normally lives there).
    """
    return {
        "id": m.id,
        "display_name": m.display_name,
        "backend": m.backend,
        "engine": m.engine,
        "port": m.port,
        "url": None,
        "aliases": list(m.aliases or []),
        "controllable": m.backend in SPAWNABLE_BACKENDS and not m.virtual,
        "ownership": OWNERSHIP_NONE,
        "pid": None,
        "reachable": False,
        "model_path": m.model_path,
        "host": host_id,
        "host_unreachable": True,
        # The owning hub did not answer, so nothing is known about its process.
        "serving_state": ServingState.UNKNOWN.value,
        "serving_reason": f"host {host_id} unreachable",
    }


def _add_failover_fields(row: Dict[str, Any], m: Model, owner_id: str) -> None:
    """Annotate a tile row with its failover chain state — only for multi-host rows.

    ``preferred_host`` is the chain's first candidate; ``failover: true``
    flags that the model is currently served off-preference (failed over),
    which the SPA renders as an amber hint on the tile's meta line. A
    dormant head (intentionally off) is not preferred: serving from the
    next member is the plan, not a failover to flag.
    """
    if len(m.host_chain) <= 1:
        return
    def _live(host_id: str) -> bool:
        profile = get_host(host_id)
        return not (profile and profile.dormant)

    preferred = next((h for h in m.host_chain if _live(h)), m.host_chain[0])
    row["preferred_host"] = preferred
    row["failover"] = owner_id != preferred


def _add_placement_fields(
    row: Dict[str, Any], m: Model, cpu_map: Dict[str, set]
) -> None:
    """Annotate a tile row with its declared placement *intent* — the
    Phase 1 registry fields the read-only placement card renders.

    Config-derived from the local registry, never trusted from a peer: the
    YAML is the fleet-wide source of truth and every hub reads the same file,
    so stamping it locally keeps the payload shape independent of the owning
    hub's version. Subscription rows (claude/gemini) have no placement
    concept — no chain, no process, no VRAM — so they carry no ``placement``
    key at all rather than an empty shell the UI would have to special-case.
    """
    if m.backend in ("claude", "gemini"):
        return
    row["placement"] = {
        # Declared chain in priority order; ``cpu`` marks the *effective*
        # device on that host — sourced from
        # ``model_registry.cpu_resident_map`` (the same source the fleet
        # summary's device hints read), so an always-CPU row (piper, a
        # whisper ``-ng`` row) is tagged everywhere, not just a chain's
        # degraded ``cpu: true`` tier. A bare ``host:`` row is a
        # 1-element chain.
        "chain": [
            {"id": h, "cpu": m.id in cpu_map.get(h, ())} for h in m.host_chain
        ],
        "startup": m.startup,
        "idle_unload_minutes": m.idle_unload_minutes,
        "est_vram_mb": m.est_vram_mb,
        # A virtual alias shares its parent row's process — its
        # placement is the parent's, so the editor never opens on it.
        "editable": not m.virtual,
    }


async def _config_block() -> Dict[str, Any]:
    """Config-as-code context for the Models tab: the models.yaml
    HEAD sha (the drift-visible config version), whether *this* hub may
    write (single-writer contract — the hub PC only), and the full fleet host
    list the chain editor offers (with ceilings for context)."""
    return {
        "sha": await config_write.config_sha_async(),
        "write_enabled": config_write.is_write_host(),
        "write_host": config_write.write_host_id(),
        "fleet_hosts": [{"id": h.id, "vram_mb": h.vram_mb} for h in all_hosts()],
    }


def _require_model(model_id: str) -> Model:
    """Resolve ``model_id`` via ``bp.resolve_model_by_id`` or raise the same
    404 every start/stop/force-stop/log handler needs — the identical
    resolve-or-404 block each one opened with before this helper existed.
    """
    target = bp.resolve_model_by_id(model_id)
    if target is None:
        raise HTTPException(status_code=404, detail=f"model {model_id!r} not enabled")
    return target


async def _forward_admin_call(
    target: Model, method: str, suffix: str, **kwargs: Any
) -> Dict[str, Any]:
    """Forward an admin models-API call to the host that actually owns
    ``target`` — used by start/stop/force-stop/log when the
    resolved model isn't local. Mirrors the local handlers' error shape
    (404/400/409 from the remote surface verbatim; 502 if the remote
    hub itself is unreachable) via the shared ``forward_admin_request``.
    """
    remote = remote_base_url(target)
    assert remote is not None
    owner = effective_owner(target) or target.host
    return await forward_admin_request(
        remote,
        f"/admin/api/models/{target.id}{suffix}",
        method=method,
        headers=remote_auth_headers(target),
        unreachable_detail=f"host {owner!r} (owns {target.id!r}) unreachable",
        **kwargs,
    )


async def _probe_device(m: Model, reachable: bool) -> Optional[str]:
    """Resolved device (cuda/cpu/mps) a reachable TTS row reports on /health.

    TTS backends resolve a real device at load time and report it on their own
    /health (tts_server.py's state.device); other backends have no comparable
    concept. Only a row already known-reachable is probed, and only a fully
    resolved value is trusted: a backend still loading reports its raw "auto"
    arg, and surfacing that would be actively misleading, so omit rather than
    guess wrong.
    """
    if not reachable or m.backend != "tts":
        return None
    body = await run_on(HOT_POLL, bp.probe_health, m, bp.LIVENESS_PROBE_TIMEOUT_S)
    dev = body.get("device") if isinstance(body, dict) else None
    if isinstance(dev, str) and dev.strip().lower() in ("cpu", "cuda", "mps"):
        return dev.strip().lower()
    return None


def _local_row(
    m: Model,
    reachable: bool,
    device: Optional[str],
    listening: Optional[Dict[int, list]],
    host_id: str,
    cpu_map: Dict[str, set],
) -> Dict[str, Any]:
    """Tile row for a model this host currently serves."""
    # Virtual aliases share an existing backend's port and own no process,
    # so they're reachable but never independently start/stop-able.
    controllable = m.backend in SPAWNABLE_BACKENDS and not m.virtual
    serving = bp.serving(m, reachable, listening) if controllable else None
    row: Dict[str, Any] = {
        "id": m.id,
        "display_name": m.display_name,
        "backend": m.backend,
        "engine": m.engine,
        "port": m.port,
        "url": m.url,
        "aliases": list(m.aliases or []),
        "controllable": controllable,
        "ownership": serving.ownership if serving else OWNERSHIP_NONE,
        "pid": serving.pid if serving else None,
        "reachable": bool(reachable),
        "model_path": m.model_path,
        "host": host_id,
    }
    if serving is not None:
        row.update(serving.payload())
    _add_failover_fields(row, m, host_id)
    _add_placement_fields(row, m, cpu_map)
    if device:
        row["device"] = device
    return row


async def _remote_owned_rows(
    remote_owned: List[Model],
    owner_by_id: Dict[str, Optional[str]],
    cpu_map: Dict[str, set],
) -> List[Dict[str, Any]]:
    """Rows for models another host serves: one fetch per distinct owning host.

    The fetches run concurrently: an inline rebuild of the listing then waits
    on the slowest peer, not on every peer's round trip added up.

    Trust the owner's own reachable/ownership/pid values: this hub has no
    local visibility into another machine's ports.
    """
    owners: Dict[str, List[Model]] = {}
    for m in remote_owned:
        owners.setdefault(owner_by_id[m.id], []).append(m)

    async def _fetch(host_id: str) -> Optional[List[Dict[str, Any]]]:
        owner_profile = get_host(host_id)
        return await remote_stats.remote_models(owner_profile) if owner_profile else None

    fetched_by_host = await asyncio.gather(*(_fetch(host_id) for host_id in owners))

    rows: List[Dict[str, Any]] = []
    for (host_id, models_for_host), fetched in zip(owners.items(), fetched_by_host):
        by_id = {r.get("id"): r for r in fetched if isinstance(r, dict)} if fetched is not None else None
        for m in models_for_host:
            remote_row = by_id.get(m.id) if by_id is not None else None
            if remote_row is not None:
                row = dict(remote_row)
                row.setdefault("host", host_id)
            else:
                row = _offline_remote_row(m, host_id)
            _add_failover_fields(row, m, host_id)
            _add_placement_fields(row, m, cpu_map)
            rows.append(row)
    return rows


# A rebuild at or past the endpoint's phone-load p95 budget names where the time
# went at info level; a faster one only at debug, as the tab rebuilds every 5 s.
_SLOW_LISTING_MS = 250.0


class _ProbeTimes:
    """Milliseconds spent in each probe of one listing rebuild, for the log."""

    def __init__(self) -> None:
        self._start = self._last = time.perf_counter()
        self._parts: List[str] = []

    def mark(self, name: str) -> None:
        now = time.perf_counter()
        self._parts.append(f"{name} {(now - self._last) * 1000:.0f}")
        self._last = now

    def log(self, local_only: bool) -> None:
        total = (self._last - self._start) * 1000
        logger.log(
            logging.INFO if total >= _SLOW_LISTING_MS else logging.DEBUG,
            "ℹ️ models listing%s rebuilt in %.0f ms: %s",
            " (local only)" if local_only else "",
            total,
            ", ".join(self._parts),
        )


@router.get("/api/models")
async def list_models_for_admin(local_only: bool = False) -> Dict[str, Any]:
    """The Models listing, answered from an in-memory snapshot.

    The Models tab polls every 5 s and a peer hub fetches ``local_only`` to
    build its own merge; building the listing costs port and HTTP probes plus
    the peer round trips, fetched concurrently (~200 ms). The snapshot answers from memory and refreshes
    behind the answer (``src/concurrency/hot_snapshot.py``); a start, stop or
    placement write here drops it, so a control never shows the old state.
    ``snapshot_age_s`` is how old the answer's data is.
    """
    snapshot = _LOCAL_LISTING if local_only else _FULL_LISTING
    body, age = await snapshot.get()
    return {**body, "snapshot_age_s": round(age, 1)}


async def _build_listing(local_only: bool) -> Dict[str, Any]:
    """Per-tile state for every enabled model — local rows computed here,
    plus any remote-owned rows merged in from the host that
    actually runs them.

    ``local_only=true`` skips the remote-merge step and returns just this
    host's own rows — used when a peer hub fetches *this* endpoint to
    build its own merge (``remote_stats.remote_models``). Without it, two
    bidirectionally cross-enabled hosts recurse into each other forever:
    A's merge calls B's `/api/models`, which (unless told not to) tries to
    merge in A's rows by calling A's `/api/models` again, and so on.

    Two pieces are expensive: probing reachability over HTTP per backend
    (each costs up to ``bp.LIVENESS_PROBE_TIMEOUT_S``, 0.4 s) and resolving
    port → PID via netstat (one shell-out per call). We fan the HTTP probes
    out concurrently, and do a single netstat snapshot up front instead of
    one per backend — O(N) → O(1) subprocesses, O(N) → O(0.4 s) wall time
    when all backends are alive.

    A reachable TTS row also gets a second, equally-fanned-out probe for
    its resolved ``device`` (cuda/cpu/mps) — see ``_probe_device`` below.
    """
    times = _ProbeTimes()
    active = resolve_host()
    all_enabled = list(enabled_models())
    # Split by *effective* owner: a multi-host-chain model counts as
    # local while this host currently serves it (failover), and as remote
    # while another candidate does — so the tiles always describe the host
    # actually running the process. Single-host rows resolve statically to
    # their ``host:`` exactly as before.
    owner_by_id = {m.id: effective_owner(m) for m in all_enabled}
    local_models = [m for m in all_enabled if owner_by_id[m.id] in (None, active.id)]
    remote_owned = [m for m in all_enabled if owner_by_id[m.id] not in (None, active.id)]

    times.mark("registry")
    # psutil gives us every listening port in ~2 ms — use it both for
    # ownership *and* as a cheap reachability gate so we never fire an
    # HTTP probe at a port that isn't bound.
    listening = await run_on(HOT_POLL, snapshot_listening_pids)
    times.mark("ports")

    reach_results = await local_reachability(local_models, listening)
    times.mark("reachability")

    device_results = await asyncio.gather(
        *(_probe_device(m, reachable) for m, reachable in zip(local_models, reach_results))
    )
    times.mark("device")

    cpu_map = cpu_resident_map()  # effective per-(model, host) device
    rows: List[Dict[str, Any]] = [
        _local_row(m, reachable, device, listening, active.id, cpu_map)
        for m, reachable, device in zip(local_models, reach_results, device_results)
    ]

    times.mark("process state")

    if not local_only:
        rows.extend(await _remote_owned_rows(remote_owned, owner_by_id, cpu_map))
        times.mark("peers")
        # TypeSafe Jev: a read-only tile for this hub's third-party egress.
        # Not a registry model and never in the peer-merge (`local_only`) listing —
        # each hub reports only its own key state.
        rows.append(server_systemone.admin_model_row(active.id))

    config = await _config_block()
    times.mark("config")
    times.log(local_only)
    return {"models": rows, "config": config}


# Older than the refresh mark, a read starts one rebuild behind its answer; the
# 5 s poll then reads data about one poll old. Past the max age (an idle spell,
# a failed refresh) the read rebuilds inline: two missed polls is the bound.
_LISTING_REFRESH_AFTER_S = 2.0
_LISTING_MAX_AGE_S = 10.0
_FULL_LISTING: HotSnapshot[Dict[str, Any]] = HotSnapshot(
    "models listing",
    lambda: _build_listing(local_only=False),
    refresh_after_s=_LISTING_REFRESH_AFTER_S,
    max_age_s=_LISTING_MAX_AGE_S,
)
_LOCAL_LISTING: HotSnapshot[Dict[str, Any]] = HotSnapshot(
    "models listing (local only)",
    lambda: _build_listing(local_only=True),
    refresh_after_s=_LISTING_REFRESH_AFTER_S,
    max_age_s=_LISTING_MAX_AGE_S,
)


def invalidate_listing() -> None:
    """Drop both listing snapshots: the next read rebuilds inline."""
    _FULL_LISTING.invalidate()
    _LOCAL_LISTING.invalidate()


def _invalidates_listing(handler: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Drop the listing once ``handler`` has acted, whatever it returned or raised.

    Dropped after the action, not before: a read rebuilding while the action
    runs would otherwise store the state from before it.
    """

    @functools.wraps(handler)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await handler(*args, **kwargs)
        finally:
            invalidate_listing()

    return wrapper


# --------------------------------------------------------------------- #
# Editable placement — the write-through-to-git path. hub-PC-only;
# validation + the git transaction live in src.config_write.
# --------------------------------------------------------------------- #

# Strong references to in-flight peer-sync tasks — a bare create_task result
# is GC-eligible and the sync would silently die mid-flight.
_PEER_SYNC_TASKS: set = set()


def _schedule_peer_sync() -> None:
    """Fire the peer sync (git pull + hub restart) at every hub peer after a
    successful config push — the immediate leg of propagation; the periodic
    drift loop (``config_drift_sync_loop``) is the catch-up net."""
    from src.fleet import remote_bootstrap
    from src.model_registry import hub_peer_ids

    async def _sync(peer: str) -> None:
        try:
            result = await remote_bootstrap.sync_host(peer)
            logger.info("🔃 post-write sync of %s: %s", peer, result)
        except Exception as exc:  # noqa: BLE001 — drift loop retries later
            logger.warning("post-write sync of %s raised: %s", peer, exc)

    for peer in hub_peer_ids():
        task = asyncio.create_task(_sync(peer))
        _PEER_SYNC_TASKS.add(task)
        task.add_done_callback(_PEER_SYNC_TASKS.discard)


@router.put("/api/models/{model_id}/placement")
@_invalidates_listing
async def model_placement_update(model_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Update a model's placement in config/models.yaml via the git-backed
    write path: validate (schema + VRAM budget, hard-reject) →
    comment-preserving YAML edit → config-bot commit → push to origin main
    → background peer sync. 403 on every host but the declared writer.
    """
    if not config_write.is_write_host():
        writer = config_write.write_host_id() or "(none configured)"
        raise HTTPException(
            status_code=403,
            detail=f"config writes are only allowed on host {writer!r} — "
                   f"this hub is {resolve_host().id!r}",
        )
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    chain, shape_errors = config_write.normalize_chain(payload.get("hosts"))
    if shape_errors:
        raise HTTPException(status_code=400, detail="; ".join(shape_errors))
    startup = str(payload.get("startup") or "").strip().lower()
    raw_idle = payload.get("idle_unload_minutes")
    idle: Any = raw_idle
    if isinstance(raw_idle, float) and raw_idle.is_integer():
        idle = int(raw_idle)
    try:
        result = await run_on(ACTION, 
            config_write.apply_placement, model_id, chain, startup, idle
        )
    except config_write.ConfigWriteError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    if result.get("changed"):
        _schedule_peer_sync()
    return result


# A refused start/stop keeps its own status so a caller (the SPA toast, a peer
# hub's reconcile loop) can tell "already in that state" from "could not do it".
_OUTCOME_STATUS = {
    OutcomeKind.ALREADY_RUNNING: 409,
    OutcomeKind.NOT_RUNNING: 409,
    OutcomeKind.LAUNCH_FAILED: 500,
    OutcomeKind.STOP_FAILED: 500,
    OutcomeKind.NOT_ENABLED: 404,
    OutcomeKind.NOT_OWNER: 403,
    OutcomeKind.UNCONFIRMED_LISTENER: 409,
}


def _outcome_response(outcome: ProcessOutcome) -> Any:
    """Render a start/stop outcome: 200 when it took effect, else its own status.
    Every body carries ``outcome`` (the kind) beside the unchanged ``detail``."""
    if outcome.ok:
        return {"ok": True, "detail": outcome.detail, "outcome": outcome.kind.value}
    return JSONResponse(
        status_code=_OUTCOME_STATUS[outcome.kind],
        content={"ok": False, "detail": outcome.detail, "outcome": outcome.kind.value},
    )


@router.post("/api/models/{model_id}/start")
@_invalidates_listing
async def model_start(model_id: str) -> Any:
    target = _require_model(model_id)
    if remote_base_url(target):
        return await _forward_admin_call(target, "POST", "/start")
    if target.virtual:
        raise HTTPException(
            status_code=400,
            detail=f"model {model_id!r} is a virtual alias of another backend — nothing to start",
        )
    if not (target.backend in SPAWNABLE_BACKENDS):
        raise HTTPException(
            status_code=400,
            detail=f"backend {target.backend!r} has no managed process (subscription-backed)",
        )
    on_demand.arm_idle_clock(model_id)
    return _outcome_response(bp.start(model_id))


@router.post("/api/models/{model_id}/stop")
@_invalidates_listing
async def model_stop(model_id: str) -> Any:
    target = _require_model(model_id)
    if remote_base_url(target):
        return await _forward_admin_call(target, "POST", "/stop")
    return _outcome_response(bp.stop(model_id))


@router.post("/api/models/{model_id}/force-stop")
@_invalidates_listing
async def model_force_stop(model_id: str) -> Dict[str, Any]:
    """Force-kill whatever process holds this model's port.

    Use when the hub doesn't own the process — e.g. a stale backend
    from a previous tray session, or a llama-server someone started
    by hand. taskkill on Windows, SIGKILL on POSIX. The hub doesn't
    know what's listening — that's the whole point — so the caller
    is implicitly saying "I take responsibility for this PID".
    """
    target = _require_model(model_id)
    if remote_base_url(target):
        return await _forward_admin_call(target, "POST", "/force-stop")
    ok, msg = bp.force_stop_external(model_id)
    if not ok:
        raise HTTPException(status_code=409, detail=msg)
    return {"ok": True, "detail": msg}


@router.get("/api/models/{model_id}/log")
async def model_log(model_id: str, limit: int = 400) -> Dict[str, Any]:
    """Tail of a managed backend's log file (``data/logs/backend-<id>.log``).

    Readable for a backend the hub spawned *and* one it inherited across a
    restart — the child owns the log fd. Empty ``lines`` (200) when the
    backend has never started; 404 only for an unknown/subscription-backed
    model that has no managed process.
    """
    target = _require_model(model_id)
    if remote_base_url(target):
        return await _forward_admin_call(target, "GET", "/log", params={"limit": limit})
    if not (target.backend in SPAWNABLE_BACKENDS):
        raise HTTPException(
            status_code=400,
            detail=f"backend {target.backend!r} has no managed process (subscription-backed)",
        )
    limit = max(1, min(limit, bp.LOG_TAIL_LINES * 10))
    lines = await run_on(HOT_POLL, bp.log_lines, model_id, limit)
    return {
        "id": model_id,
        "lines": lines,
        "path": f"data/logs/backend-{model_id}.log",
    }


def _silent_wav(seconds: float = 0.5, rate: int = 16000) -> bytes:
    """A tiny mono 16-bit PCM WAV of silence, built in memory.

    Just enough for whisper-server to decode and return a (blank)
    transcription — proves the backend can actually run inference, not
    merely that its port is open. 0.5s (not the original 0.1s): FluidAudio's
    Parakeet worker rejects anything under ~0.3s as invalidAudioData;
    whisper.cpp tolerates any length so the longer default doesn't regress it.
    """
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds))
    return buf.getvalue()


# Long enough for an upstream's one-line reason, short enough for a toast.
_PING_ERROR_MAX_CHARS = 200


def _ping_result(r: Any, latency_ms: float) -> Dict[str, Any]:
    """Shape a backend probe response into the tile's ping payload."""
    body: Dict[str, Any] = {}
    try:
        body = r.json()
    except Exception:  # noqa: BLE001
        body = {"raw": r.text[:300]}
    usage = body.get("usage") if isinstance(body, dict) else None
    return {
        "ok": r.is_success,
        "status": r.status_code,
        "latency_ms": round(latency_ms, 1),
        "usage": usage or {},
        "error": "" if r.is_success else upstream_detail(r)[:_PING_ERROR_MAX_CHARS],
    }


def _audio_ping_result(r: Any, latency_ms: float) -> Dict[str, Any]:
    """Shape a TTS probe response — audio bytes aren't JSON, so
    :func:`_ping_result` would mis-parse them (ok = 2xx, no usage payload)."""
    return {
        "ok": r.is_success,
        "status": r.status_code,
        "latency_ms": round(latency_ms, 1),
        "usage": {"audio_bytes": len(r.content)} if r.is_success else {},
        "error": "" if r.is_success else upstream_detail(r)[:_PING_ERROR_MAX_CHARS],
    }


async def _timed_probe(
    url: str,
    *,
    timeout: float,
    shape: Callable[[Any, float], Dict[str, Any]] = _ping_result,
    **post_kwargs: Any,
) -> Dict[str, Any]:
    """POST one probe through the hub and time it.

    A transport failure (hub unreachable, timeout) becomes the tile's
    ``status: 0`` envelope; any HTTP response is handed to ``shape`` with
    the measured latency.
    """
    import httpx

    # The pooled client exists before the clock starts, so latency_ms is the
    # backend's response time and not the ~0.26 s an httpx client costs to build.
    client = get_async_client()
    t0 = time.monotonic_ns()
    try:
        r = await client.post(url, timeout=timeout, **post_kwargs)
    except httpx.HTTPError as exc:
        logger.warning("⚠️ model ping of %s failed: %s: %s", url, type(exc).__name__, exc)
        return {
            "ok": False,
            "status": 0,
            "latency_ms": (time.monotonic_ns() - t0) / 1e6,
            "error": type(exc).__name__,
        }
    return shape(r, (time.monotonic_ns() - t0) / 1e6)


# A person is waiting and a ComfyUI mid-generation answers slowly, so this is
# far longer than the liveness sweep's budget.
_IMAGE_PING_TIMEOUT_S = 5.0


async def _image_ping(target: Model) -> Dict[str, Any]:
    """Ask whether an image row's ComfyUI server answers.

    A generation would load the weights onto the GPU, so the server's own
    liveness read is the whole probe. A row another host owns is asked there,
    because image traffic is not proxied between hubs.
    """
    if remote_base_url(target) is not None:
        return await _forward_admin_call(target, "POST", "/ping")
    t0 = time.monotonic_ns()
    up = await run_on(HOT_POLL, bp.is_reachable, target, _IMAGE_PING_TIMEOUT_S)
    return {
        "ok": up,
        "status": 200 if up else 503,
        "latency_ms": round((time.monotonic_ns() - t0) / 1e6, 1),
        "usage": {},
        "error": "" if up else "the image server is not answering; start the model",
    }


@router.post("/api/models/{model_id}/ping")
async def model_ping(model_id: str) -> Dict[str, Any]:
    """Probe the backend through the hub and report latency.

    Confirms the backend actually answers, not just that the port is open.
    The probe is protocol-aware: chat/ASR backends speak different APIs, so
    a chat ping at a whisper row would always 400. Whisper rows get a real
    audio transcription probe instead, image rows a server liveness read, and
    everything else a 1-token chat probe. For subscription-backed claude/gemini rows the alias resolves
    inside the hub the same way as any other request.
    """
    target = bp.resolve_model_by_id(model_id)
    if target is None:
        # Could still be a claude/gemini row — those aren't backed by
        # backend_process but are still resolvable in the registry.
        target = resolve_model(model_id)
    if target is None:
        raise HTTPException(status_code=404, detail=f"unknown model {model_id!r}")

    if target.backend == "comfyui":
        return await _image_ping(target)

    from src.host_profile import hub_port

    base = f"http://127.0.0.1:{hub_port()}"
    # Every probe below goes through the hub with model=display_name, which
    # routes it to this exact backend and keeps the hit in the observability ring.
    if target.backend == "whisper":
        # Whisper speaks the OpenAI audio API, not chat — send a tiny silent
        # clip to the transcription proxy. Generous timeout: a lazy/CPU
        # whisper backend may cold-load.
        return await _timed_probe(
            f"{base}/v1/audio/transcriptions",
            timeout=60.0,
            files={"file": ("ping.wav", _silent_wav(), "audio/wav")},
            # Names a probe, so its silent clip is not saved as a dictation.
            headers={"X-Client-Id": "local-llm-hub/model-ping"},
            data={"model": target.display_name},
        )

    if target.backend == "tts":
        # TTS speaks the OpenAI /v1/audio/speech shape, not chat — synthesize
        # a short phrase. Generous timeout: a cold TTS backend may still be
        # warming weights.
        return await _timed_probe(
            f"{base}/v1/audio/speech",
            timeout=120.0,
            shape=_audio_ping_result,
            json={"model": target.display_name, "input": "ping", "response_format": "wav"},
        )

    return await _timed_probe(
        f"{base}/v1/messages",
        timeout=20.0,
        json={
            "model": target.display_name,
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "ping"}],
        },
    )
