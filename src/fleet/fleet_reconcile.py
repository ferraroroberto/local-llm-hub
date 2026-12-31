"""Fleet reconcile — converge each host to its registry-derived desired state.

Step 2 of the always-on control plane: the desired
running set per host is **derived from ``config/models.yaml``**
(``model_registry.desired_placement()`` — ``startup: eager`` rows on their
preferred chain host).
For every host with desired models, one pass makes the live fleet match the
registry:

  * an **unreachable** satellite that ``can_ssh`` → wake it via
    ``remote_bootstrap.bootstrap_host`` (the hub PC holds the forced-command
    key); once it answers, converge it in the same pass;
  * a **reachable remote** host → start any desired model not up via its own
    hub's models API. No profile write-through is needed: the peer
    self-boots its desired set from its *own* synced ``models.yaml``
    (``server_lifecycle._autostart_configured_backends`` →
    ``model_registry.desired_model_ids``), even when the hub PC is down;
  * the **local** (control-node) host → start its desired models via
    ``backend_process.start`` directly.

The periodic pass (:func:`reconcile_once`) is **additive**: it starts missing
desired models but never stops one that was started by hand. ``startup:
on_demand`` rows are never in the desired set — ``src.on_demand`` owns
their load/unload lifecycle, so an idle-unloaded or hand-stopped on-demand
model staying down is by design (resurrecting a stopped on-demand model
would fight that lifecycle). Stopping an eager
model permanently is a config edit: flip its row to ``on_demand`` or move its
chain in ``models.yaml``.

**Maintenance gate:** this loop's own always-on convergence would race
``model_failover.py`` — a deliberately-stopped peer would get SSH-resurrected
here within seconds, well inside ``model_failover``'s ``fail_after_s`` window,
so failover could never trigger on a drill-induced outage. :func:`reconcile_once`
checks ``src.fleet.fleet_maintenance.is_under_maintenance`` per host and skips a
drained host entirely (no wake, no bootstrap, no start) until its window
expires or is cleared via ``/admin/api/fleet-maintenance`` — see that module's
docstring for the full contract.

Everything leans on existing idempotency: ``backend_process.start`` adopts a
reachable port and no-ops if already running, and a forwarded ``/start`` returns
409 with outcome ``already_running`` — both treated as success here — so the loop is safe to
run every few minutes forever. Framework-free (raw ``httpx`` peer calls,
soft-failing dicts) exactly like ``remote_bootstrap``, so it stays unit-testable
with no FastAPI app in the loop.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List

import httpx

from src.concurrency.pools import ACTION, FAN_OUT, run_on

from ..http_client import get_async_client
from ..process.process_supervisor import OutcomeKind
from .remote_proxy import remote_auth_headers
from .wake_on_lan import WakeOnLanError, send_wake

logger = logging.getLogger(__name__)

# The reconcile cadence: a pass on boot, then every few minutes.
# Env-overridable so a test rig or a jumpier fleet can retune without a code
# change ("configurable" per the issue). A short boot delay lets local autostart
# + backend inheritance settle first, so the first pass sees accurate running
# state instead of racing ``_autostart_configured_backends`` into a double-spawn.
FLEET_RECONCILE_INTERVAL_S = float(
    os.environ.get("LOCAL_LLM_HUB_FLEET_RECONCILE_INTERVAL_S", "300")
)
FLEET_RECONCILE_BOOT_DELAY_S = float(
    os.environ.get("LOCAL_LLM_HUB_FLEET_RECONCILE_BOOT_DELAY_S", "20")
)
_PEER_TIMEOUT_S = 30.0


# --------------------------------------------------------------------------- #
# Peer transport — raw httpx, soft-failing (no FastAPI HTTPException in a loop).
# --------------------------------------------------------------------------- #
def _peer_base(owner: Any) -> str:
    """Peer hub base URL via the dial resolver — LAN address while it
    answers, tailnet name when it doesn't. The preceding ``peer_health`` call
    in every converge path has already warmed the resolver's last-known-good
    cache, so this is a dict lookup in practice, not a probe."""
    from ..host_profile import hub_port
    from . import remote_stats
    address = remote_stats.dial_address(owner) or owner.address
    return f"http://{address}:{hub_port()}"


# A peer's 409 outcomes that mean "already in the requested state".
_PEER_NO_OP_OUTCOMES = frozenset({OutcomeKind.ALREADY_RUNNING.value, OutcomeKind.NOT_RUNNING.value})


async def _remote_model_action(host_id: str, base: str, model_id: str, action: str) -> Dict[str, Any]:
    """POST ``/admin/api/models/{id}/{start|stop}`` to a peer hub.

    A 409 whose ``outcome`` is ``already_running`` / ``not_running`` is a benign
    no-op — the whole point of the additive loop is that repeated starts
    converge — so it counts as ``ok``. A peer on an older build sends no
    ``outcome`` and answered every refusal with 409; its bare 409 keeps that old
    ok reading so a rolling update never flips a healthy fleet to failing.
    Anything else (a 500 ``launch_failed``, a 404 ``not_enabled``…) is a real
    failure and is reported with the peer's detail.
    """
    try:
        r = await get_async_client().post(
            f"{base}/admin/api/models/{model_id}/{action}",
            headers=remote_auth_headers(host_id),
            timeout=_PEER_TIMEOUT_S,
        )
    except httpx.HTTPError as exc:
        logger.warning("⚠️ fleet reconcile: %s %s on %s failed: %s: %s", action, model_id, host_id, type(exc).__name__, exc)
        return {"ok": False, "error": type(exc).__name__}
    try:
        body = r.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    outcome = body.get("outcome")
    if r.status_code < 400:
        ok = True
    elif r.status_code == 409:
        ok = outcome is None or outcome in _PEER_NO_OP_OUTCOMES
    else:
        ok = False
    result: Dict[str, Any] = {"ok": ok, "status": r.status_code}
    if outcome is not None:
        result["outcome"] = outcome
    if not ok:
        result["detail"] = body.get("detail") or r.text[:300]
        logger.warning(
            "⚠️ fleet reconcile: %s %s on %s -> HTTP %s %s: %s",
            action, model_id, host_id, r.status_code, outcome or "", result["detail"],
        )
    return result


# --------------------------------------------------------------------------- #
# Per-host convergence.
# --------------------------------------------------------------------------- #
async def _reconcile_local(desired: List[str]) -> Dict[str, Any]:
    """Start the control node's own desired models directly (idempotent)."""
    from ..process import backend_process as bp

    started: List[Dict[str, Any]] = []
    for model_id in desired:
        try:
            outcome = await run_on(ACTION, bp.start, model_id)
        except Exception as exc:  # noqa: BLE001 — a bad row must not abort the pass
            logger.warning("fleet reconcile: local start %s raised: %s", model_id, exc)
            started.append({"id": model_id, "ok": False, "detail": str(exc)})
            continue
        started.append({
            "id": model_id, "ok": outcome.converged,
            "outcome": outcome.kind.value, "detail": outcome.detail,
        })
        logger.info("fleet reconcile: local %s -> %s", model_id, outcome.detail)
    return {"local": True, "reachable": True, "started": started}


async def _reconcile_remote(host_id: str, desired: List[str]) -> Dict[str, Any]:
    """Wake (if needed) + start the desired models on a peer."""
    from ..host_profile import get_host
    from . import remote_bootstrap, remote_stats

    owner = get_host(host_id)
    if owner is None or not owner.address:
        return {"reachable": False, "error": "no address configured"}

    health = await remote_stats.peer_health(host_id)
    reachable = bool(health.get("reachable"))
    woke: Any = None
    wol_sent = False
    if not reachable:
        # True power-on beneath the SSH bootstrap: a
        # MAC-registered satellite may be fully off, where SSH can't reach it.
        # Fire-and-continue by design — a cold boot takes minutes while this
        # pass's reachability budget is seconds, so we never wait on the wake
        # here; the next periodic pass finds the box up and converges.
        if owner.mac:
            try:
                await run_on(FAN_OUT, send_wake, owner.mac)
                wol_sent = True
                logger.info("fleet reconcile: WOL packet sent to %s (%s)", host_id, owner.mac)
            except WakeOnLanError as exc:
                logger.warning("fleet reconcile: WOL send to %s failed: %s", host_id, exc)
        if not owner.can_ssh:
            return {"reachable": False, "wol_sent": wol_sent, "error": "unreachable, cannot ssh"}
        woke = await remote_bootstrap.bootstrap_host(host_id)
        reachable = bool(woke.get("ok"))
        logger.info("fleet reconcile: wake %s -> reachable=%s", host_id, reachable)
        if not reachable:
            # Couldn't bring it up this pass — the next pass will retry.
            return {"reachable": False, "wol_sent": wol_sent, "woke": woke}

    base = _peer_base(owner)
    started: List[Dict[str, Any]] = []
    for model_id in desired:
        started.append({"id": model_id, **await _remote_model_action(host_id, base, model_id, "start")})
    return {
        "reachable": True,
        "wol_sent": wol_sent,
        "woke": woke,
        "started": started,
    }


async def _reconcile_host(host_id: str, desired: List[str], active_id: str) -> Dict[str, Any]:
    if host_id == active_id:
        return await _reconcile_local(desired)
    return await _reconcile_remote(host_id, desired)


async def reconcile_once() -> Dict[str, Any]:
    """One additive convergence pass over the registry-derived fleet state.

    Starts every desired-but-not-running model (waking an offline can-ssh
    satellite first). Never stops anything — de-provisioning a model is a
    ``models.yaml`` edit (``startup: on_demand`` / a chain move), not this
    loop's job. A host with an empty desired set is omitted from the derived
    placement entirely: no models to run means no reason to wake it.

    A hub run from a linked worktree converges only its own machine: a branch's
    placement must not wake, sync or start anything on a peer.
    """
    from ..host_profile import get_host, primary_checkout
    from ..host_profile import resolve as resolve_host
    from ..model_registry import desired_placement
    from . import fleet_maintenance

    placement = desired_placement()
    active_id = resolve_host().id
    in_worktree = primary_checkout() is not None
    results: Dict[str, Any] = {}
    for host_id, desired in placement.items():
        if not desired:
            continue
        if in_worktree and host_id != active_id:
            results[host_id] = {"worktree": True, "reachable": None}
            continue
        profile = get_host(host_id)
        if profile is not None and profile.dormant and host_id != active_id:
            # Intentionally off: no Wake-on-LAN, no bootstrap, no start.
            results[host_id] = {"dormant": True, "reachable": None}
            continue
        if fleet_maintenance.is_under_maintenance(host_id):
            logger.info("fleet reconcile: host %s is under maintenance — skipping", host_id)
            results[host_id] = {"maintenance": True, "reachable": None}
            continue
        try:
            results[host_id] = await _reconcile_host(host_id, list(desired), active_id)
        except Exception as exc:  # noqa: BLE001 — one bad host must not abort the sweep
            logger.warning("fleet reconcile: host %s raised: %s", host_id, exc)
            results[host_id] = {"ok": False, "error": str(exc)}
    return results
