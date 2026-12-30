"""Machines console API — the fleet machine console behind the SPA's
Machines tab.

  * ``GET  /admin/api/machines/status`` — every enrolled machine as a probed
    card (reachability, uptime, actions, host stats). The tab's poll.
  * ``GET  /admin/api/machines/dormant`` and ``PUT .../{id}/dormant`` — read
    and set the per-machine dormant flag (intentionally off) behind
    Settings › Machines; the write lands in ``machines.local.yaml`` only.
  * ``GET  /admin/api/machines/health`` — this machine's health-watch
    verdict (leaks and pressure, ``ok``/``watch``/``act``/``unknown``) for
    the Machines view and the launcher.
  * ``GET  /admin/api/machines/processes`` — every process on this machine
    with its counters and its owner (fleet, non-fleet or unknown).
  * ``GET  /admin/api/machines/flags`` — the processes that look stuck,
    runaway or orphaned, each with its reason and readings.
  * ``GET  /admin/api/machines/docker-wsl`` — Docker's engine and containers,
    WSL's distributions and the memory of its virtual machine.
  * ``GET  /admin/api/machines/report`` — RAM, CPU, commit, kernel pools,
    free space per drive and the top offenders, each with its own state.
  * ``GET  /admin/api/machines/hygiene`` — what a log and temp cleanup would
    remove, one line per declared task. Nothing is deleted.
  * ``GET  /admin/api/machines/self`` — this machine's own detailed snapshot
    (CPU/RAM/GPU/disk/uptime/version). Also fetched cross-host by a peer's
    aggregator, so it rides the normal bearer-token/loopback middleware.
  * ``POST /admin/api/machines/{id}/reboot`` and ``.../shutdown`` —
    destructive power actions over the hub user's own general SSH. The
    active hub host is refused (it is the excluded destructive case).
  * ``POST /admin/api/machines/{id}/wake`` — fire-and-forget Wake-on-LAN
    for a machine with a configured ``mac``. Unlike reboot/shutdown
    this legitimately targets a powered-down box, so it is not gated on
    reachability — only on having a MAC and not being the hub's own host.
  * ``GET  /admin/api/machines/{id}/runner`` and ``POST .../runner/{verb}`` —
    the GitHub Actions runner a machine hosts: the service and GitHub's view
    side by side, and start / stop / install over the hub user's own SSH. The
    verbs answer with the outcome of a re-read, not of the request.
  * ``GET  /admin/api/machines/{id}/rdp`` — download a generated ``.rdp``
    launcher for the machine's Remote-Desktop action.
  * ``GET  /admin/api/machines/terminal/status`` — is the in-browser SSH
    terminal engine (app-launcher's session-host) available here?
  * ``WS   /admin/api/machines/{id}/terminal`` — proxy an ``ssh`` PTY session
    from app-launcher's session-host to the browser (Step 3).

The read-only probes are loopback-bypass-safe like the other admin reads;
the power actions ride the normal bearer-token middleware (they trigger real
remote/host actions), matching ``hosts.py``'s bootstrap/sync stance. The
terminal proxy applies the *same* rules but has to do it in-route via
``middleware.authorize_websocket``: the middleware is a
``BaseHTTPMiddleware`` and so never runs for a ``websocket``-scope
connection.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict

import websockets
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from starlette.responses import Response

from app_web.middleware import admin_token_from_state, authorize_websocket
from src import config_write
from src.concurrency.pools import ACTION, run_on
from src.fleet import actions_runner, machine_console, remote_bootstrap, ssh_terminal
from src.fleet.wake_on_lan import WakeOnLanError, send_wake
from src.health import hygiene
from src.health import watch as health_watch
from src.health.probes import docker_wsl, tailscale_keys
from src.health.processes import machine_report, process_flags, process_list
from src.health.resources import resource_watch
from src.host_profile import all_hosts, get_host, resolve
from src.safe_files.safe_redact import redact

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api/machines/status")
async def machines_status() -> Dict[str, Any]:
    """Every enrolled machine as a probed card (the Machines tab poll)."""
    return await machine_console.machines_status()


@router.get("/api/machines/self")
async def machine_self() -> Dict[str, Any]:
    """This machine's own detailed snapshot — used for its own card and
    fetched cross-host by a peer's aggregator."""
    return await machine_console.self_snapshot()


@router.get("/api/machines/health")
async def machines_health() -> Dict[str, Any]:
    """This machine's health-watch verdict (leaks and pressure) with its
    reasons, suggested fix, top offenders and recent act/cleared alerts, and
    every tailnet node's key state. In memory only, so it is cheap to poll."""
    return {"host_id": resolve().id, **health_watch.WATCH.current(),
            "tailscale_keys": tailscale_keys.WATCH.block()}


@router.get("/api/machines/resources")
async def machines_resources() -> Dict[str, Any]:
    """This machine's RAM, free-space and per-drive latency state, the alerts
    sent, and the weekly stall summary per drive (`stalls`). In memory only,
    so it is cheap to poll."""
    return {"host_id": resolve().id, **resource_watch.WATCH.current()}


@router.get("/api/machines/processes")
async def machines_processes() -> Dict[str, Any]:
    """Every process on this machine with its counters and owner. Read when
    asked, at most every few seconds; a field that could not be read is null
    and named in the row's ``unread``."""
    body, age_s = await process_list.SNAPSHOT.get()
    return {"host_id": resolve().id, **body, "age_s": round(age_s, 1)}


@router.get("/api/machines/flags")
async def machines_flags() -> Dict[str, Any]:
    """The processes on this machine that look stuck, runaway or orphaned.
    Detection only. A check that could not be made says ``unknown`` with its
    reason, so an empty list is only good news where the check is ``ok``."""
    return {"host_id": resolve().id, **await process_flags.current()}


@router.get("/api/machines/docker-wsl")
async def machines_docker_wsl() -> Dict[str, Any]:
    """Docker's and WSL's own health on this machine. Reading never starts
    either; a stopped engine says so, one that cannot be read is ``unknown``."""
    body, age_s = await docker_wsl.SNAPSHOT.get()
    return {"host_id": resolve().id, **body, "age_s": round(age_s, 1)}


@router.get("/api/machines/report")
async def machines_report() -> Dict[str, Any]:
    """This machine's resources in one answer, from what the watches hold in
    memory. A section that was not read says ``unknown`` and gives no value."""
    return {"host_id": resolve().id,
            **machine_report.build(health_watch.WATCH.current(), resource_watch.WATCH.current())}


@router.get("/api/machines/hygiene")
async def machines_hygiene() -> Dict[str, Any]:
    """Files and bytes past each declared cleanup task's bound. Report only;
    a task that could not be read says ``unknown`` and gives no number."""
    body, age_s = await hygiene.SNAPSHOT.get()
    return {"host_id": resolve().id, **body, "age_s": round(age_s, 1)}


@router.get("/api/machines/dormant")
async def machines_dormant() -> Dict[str, Any]:
    """Every peer with its dormant flag — config only, no live probe — for
    Settings › Machines. The machine the hub runs on is left out: it cannot
    be dormant."""
    active_id = resolve().id
    return {"machines": [
        {"id": h.id, "display_name": h.display_name or h.id, "role": h.role or "", "dormant": h.dormant}
        for h in all_hosts() if h.id != active_id
    ]}


@router.put("/api/machines/{host_id}/dormant")
async def machine_set_dormant(host_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Mark a machine dormant (intentionally off) or back, in the
    machine-local ``machines.local.yaml``. Takes effect at once — the
    parsed config is re-read — and survives a restart."""
    try:
        changed = await run_on(ACTION, 
            config_write.set_host_dormant, host_id, payload.get("dormant")
        )
    except config_write.ConfigWriteError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    return {"ok": True, "id": host_id, "dormant": bool(payload["dormant"]), "changed": changed}


def _require_power_target(host_id: str):
    """Resolve a reboot/shutdown target or raise. Refuses the active hub
    host (the excluded destructive case) and SSH-less peers."""
    if host_id == resolve().id:
        raise HTTPException(status_code=400, detail="refusing to power-cycle the hub host")
    host = get_host(host_id)
    if host is None:
        raise HTTPException(status_code=404, detail=f"unknown machine {host_id!r}")
    if not host.can_ssh:
        raise HTTPException(status_code=400, detail=f"{host_id!r} has no SSH channel for power actions")
    return host


@router.post("/api/machines/{host_id}/reboot")
async def machine_reboot(host_id: str) -> Dict[str, Any]:
    _require_power_target(host_id)
    logger.info("♻️ /admin/api/machines/%s/reboot", host_id)
    result = await remote_bootstrap.reboot_host(host_id)
    if not result["ok"]:
        raise HTTPException(status_code=502, detail=result["detail"])
    return result


@router.post("/api/machines/{host_id}/shutdown")
async def machine_shutdown(host_id: str) -> Dict[str, Any]:
    _require_power_target(host_id)
    logger.info("⏻ /admin/api/machines/%s/shutdown", host_id)
    result = await remote_bootstrap.shutdown_host(host_id)
    if not result["ok"]:
        raise HTTPException(status_code=502, detail=result["detail"])
    return result


def _require_wake_target(host_id: str):
    """Resolve a wake target or raise. Unlike reboot/shutdown, wake
    legitimately targets a box that is powered down — no reachability
    check — but it still refuses the hub's own host (waking a box the hub
    is already running on is meaningless) and requires a configured `mac`."""
    if host_id == resolve().id:
        raise HTTPException(status_code=400, detail="refusing to wake the hub host")
    host = get_host(host_id)
    if host is None:
        raise HTTPException(status_code=404, detail=f"unknown machine {host_id!r}")
    if not host.mac:
        raise HTTPException(status_code=400, detail=f"{host_id!r} has no MAC address configured for wake")
    return host


@router.post("/api/machines/{host_id}/wake")
async def machine_wake(host_id: str) -> Dict[str, Any]:
    """Fire-and-forget Wake-on-LAN — no confirmation loop, no
    reachability polling; the caller only learns the packet was sent."""
    host = _require_wake_target(host_id)
    logger.info("🌅 /admin/api/machines/%s/wake", host_id)
    try:
        send_wake(host.mac)
    except WakeOnLanError as exc:
        raise HTTPException(status_code=502, detail=redact(exc)) from exc
    return {"ok": True, "sent": True}


@router.get("/api/machines/{host_id}/runner")
async def machine_runner(host_id: str, fresh: bool = False) -> Dict[str, Any]:
    """The machine's Actions runner: service state, GitHub online/busy, the
    latest workflow result and the boot facts. A source that cannot be read
    comes back ``unknown`` inside a 200; only an unconfigured machine is an
    error. ``fresh`` skips the short GitHub cache."""
    try:
        return await actions_runner.status(host_id, fresh=fresh)
    except actions_runner.RunnerRefused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc


@router.post("/api/machines/{host_id}/runner/{verb}")
async def machine_runner_verb(host_id: str, verb: str) -> Dict[str, Any]:
    """Start, stop or install the runner service, then re-read both sources.
    ``ok`` is true only when the service and GitHub both match the verb;
    ``outcome`` says which half lagged. A verb the current state forbids (stop
    while a job runs, start on a running service) is a 409 with the reason."""
    logger.info("🏃 /admin/api/machines/%s/runner/%s", host_id, verb)
    try:
        return await actions_runner.run_verb(host_id, verb)
    except actions_runner.RunnerRefused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc


@router.get("/api/machines/{host_id}/rdp")
async def machine_rdp(host_id: str) -> Response:
    """Download a generated ``.rdp`` launcher for the machine."""
    generated = machine_console.rdp_file(host_id)
    if generated is None:
        raise HTTPException(status_code=404, detail=f"{host_id!r} has no RDP target configured")
    filename, content = generated
    logger.info("🖥️ /admin/api/machines/%s/rdp", host_id)
    return Response(
        content=content,
        media_type="application/x-rdp",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/api/machines/terminal/status")
async def terminal_status() -> Dict[str, Any]:
    """Is the in-browser SSH terminal engine available on this host?"""
    return await ssh_terminal.terminal_status()


def _admin_token_getter(websocket: WebSocket):
    """Read the admin token off the sub-app's state via the same accessor
    ``app_web/server.py`` hands :class:`BearerTokenMiddleware`. Deferred to
    call time (not handshake time) because ``webapp_config`` is reloaded on
    the app's state, so a cached value would go stale."""
    return lambda: admin_token_from_state(websocket.app.state)


@router.websocket("/api/machines/{host_id}/terminal")
async def machine_terminal(websocket: WebSocket, host_id: str) -> None:
    """Proxy an ``ssh <user>@<host>`` PTY session (app-launcher's session-
    host) to the browser.

    The handshake is gated *before* ``accept()`` by
    ``middleware.authorize_websocket`` — ``BaseHTTPMiddleware`` (and so
    ``BearerTokenMiddleware``) only runs for ``http`` scope and never sees a
    websocket, so this route carries the check itself rather than inheriting
    it. Same trust rules as every other admin route (loopback bypass,
    proxied-loopback detection, ``extra_allowlist``, then bearer header or
    a single-use ``?ticket=`` — which is what the SPA appends).

    Creates the session upstream, then pumps frames both ways until either
    side closes. On any setup failure the socket is accepted just long
    enough to send one JSON error frame, so the SPA can show why the
    terminal didn't open instead of a silent close."""
    if not await authorize_websocket(websocket, _admin_token_getter(websocket)):
        return
    # security-exempt: authorize_websocket above refuses another site's page or a caller without a ticket
    await websocket.accept()
    host = get_host(host_id)
    if host is None or not host.can_ssh:
        await _close_with_error(websocket, "machine has no SSH terminal")
        return

    created = await ssh_terminal.create_ssh_session(host)
    if not created["ok"]:
        await _close_with_error(websocket, created["error"])
        return

    upstream_url = ssh_terminal.session_host_ws_url(created["session_id"])
    try:
        async with websockets.connect(upstream_url, max_size=None) as upstream:
            await _pump(websocket, upstream)
    except Exception as exc:  # noqa: BLE001 — connection / proxy failure
        logger.warning("⚠️ terminal proxy for %s failed: %s", host_id, exc)
        await _close_with_error(websocket, "terminal stream ended")


async def _close_with_error(websocket: WebSocket, message: str) -> None:
    """Best-effort: send one error frame, then close."""
    try:
        await websocket.send_json({"type": "error", "message": message})
    except Exception:  # noqa: BLE001 — socket may already be gone
        pass
    try:
        await websocket.close()
    except Exception:  # noqa: BLE001
        pass


async def _pump(client: WebSocket, upstream: "websockets.WebSocketClientProtocol") -> None:
    """Bidirectional relay between the browser and the session-host.

    Browser→upstream frames are JSON (``input``/``resize``) and upstream→
    browser frames are raw terminal text — the session-host's documented
    wire contract; we relay bytes/text verbatim without interpreting them."""

    async def browser_to_upstream() -> None:
        try:
            while True:
                msg = await client.receive_text()
                await upstream.send(msg)
        except (WebSocketDisconnect, Exception):  # noqa: BLE001
            return

    async def upstream_to_browser() -> None:
        try:
            async for msg in upstream:
                if isinstance(msg, bytes):
                    await client.send_bytes(msg)
                else:
                    await client.send_text(msg)
        except Exception:  # noqa: BLE001
            return

    done, pending = await asyncio.wait(
        {asyncio.create_task(browser_to_upstream()), asyncio.create_task(upstream_to_browser())},
        return_when=asyncio.FIRST_COMPLETED,
    )
    for task in pending:
        task.cancel()
