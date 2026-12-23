"""Tailscale node keys: how long each tailnet machine has before its key expires.

A node whose key expires drops off the tailnet without a word, so every hub reads
``tailscale status --json`` on a slow cadence and serves each node's key state in
the ``tailscale_keys`` block of the health payload. The block stays out of this
machine's own verdict: another machine's key is not this machine's leak or
pressure, and a key left expired would hold the verdict at ``act`` and hide the
next real problem.

Only the config write host raises alerts, because every hub on the tailnet sees
the same keys. An alert is raised once per node, state and expiry date, remembered
in the resource watch's alert state, so neither the next read nor a hub restart
repeats it and a renewed key starts afresh.

It is read-only: it runs ``tailscale status`` and nothing else. Re-authenticating
a node is the owner's step.
"""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from src import config_write
from src.health import settings
from src.health.core import periodic
from src.health.resources import resource_alert
from src.health.resources.resource_store import ResourceStore
from src.host_profile import all_hosts
from src.no_window import NO_WINDOW

logger = logging.getLogger(__name__)

_READ_TIMEOUT_S = 15
_MAX_ALERTS = 20
_DAY_S = 86400.0
# A known problem outranks a blind spot, and a blind spot is never ok.
_RANK = {"ok": 0, "unknown": 1, "warning": 2, "critical": 3}
FIX = ("Re-authenticate the node (run `tailscale up` on it); for an always-on machine also "
       "disable key expiry in the Tailscale admin console")

# () -> (stdout, error): exactly one of the two is set.
Reader = Callable[[], Tuple[Optional[str], Optional[str]]]


def read_status() -> Tuple[Optional[str], Optional[str]]:
    """The raw ``tailscale status --json`` output, or why it could not be read."""
    exe = shutil.which("tailscale")
    if exe is None:
        return None, "the tailscale command was not found"
    try:
        done = subprocess.run([exe, "status", "--json"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=_READ_TIMEOUT_S, creationflags=NO_WINDOW,
                              check=False)
    except subprocess.TimeoutExpired:
        return None, f"tailscale status did not answer in {_READ_TIMEOUT_S} s"
    except OSError as exc:
        return None, f"tailscale status did not run ({type(exc).__name__})"
    if done.returncode != 0:
        return None, f"tailscale status exited {done.returncode}"
    return done.stdout, None


def _fleet_names() -> Dict[str, str]:
    """Tailnet DNS name -> fleet machine id, for the machines the hub knows."""
    return {h.tailscale.rstrip(".").lower(): h.id for h in all_hosts() if h.tailscale}


def _parse_expiry(value: Any) -> Optional[datetime]:
    """An ISO expiry as an aware UTC time; raises ``ValueError`` on anything else."""
    if not isinstance(value, str):
        raise ValueError("expiry is not text")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    # Go writes an unset time as year 1.
    if parsed.year <= 1:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def judge_node(node: Dict[str, Any], *, now: float, warn_days: float, is_self: bool,
               names: Dict[str, str]) -> Dict[str, Any]:
    """One node's key state. A node that reports no expiry has key expiry disabled."""
    dns = str(node.get("DNSName") or "").rstrip(".").lower()
    name = names.get(dns) or node.get("HostName") or "unnamed node"
    out = {"id": str(node.get("ID") or dns or name), "name": name, "self": is_self, "state": "unknown",
           "days_left": None, "expires_at": None, "reason": f"{name}: key expiry not readable", "fix": None}
    try:
        expiry = _parse_expiry(node["KeyExpiry"]) if node.get("KeyExpiry") else None
    except ValueError:
        expiry = None
        if node.get("Expired") is not True:
            return out
    days = None if expiry is None else (expiry.timestamp() - now) / _DAY_S
    out["days_left"] = None if days is None else round(days, 1)
    out["expires_at"] = None if expiry is None else expiry.strftime("%Y-%m-%dT%H:%M:%SZ")
    on = "" if expiry is None else f" ({expiry:%Y-%m-%d})"
    if node.get("Expired") is True or (days is not None and days <= 0):
        out.update(state="critical", reason=f"{name}: Tailscale key has expired{on}", fix=FIX)
    elif days is None:
        out.update(state="ok", reason=f"{name}: key expiry is disabled")
    elif days <= warn_days:
        out.update(state="warning", reason=f"{name}: Tailscale key expires in {days:.1f} days{on}", fix=FIX)
    else:
        out.update(state="ok", reason=f"{name}: key valid for {days:.0f} days")
    return out


def judge(raw: str, *, now: float, warn_days: float, names: Dict[str, str]) -> List[Dict[str, Any]]:
    """Every node's key state from one status read; ``ValueError`` when it is not a usable status."""
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("BackendState") != "Running":
        raise ValueError("Tailscale is not running")
    me, peers = data.get("Self"), data.get("Peer") or {}
    if not isinstance(me, dict) or not isinstance(peers, dict):
        raise ValueError("tailscale status lists no nodes")
    rows = [(me, True)] + [(p, False) for p in peers.values() if isinstance(p, dict)]
    return [judge_node(n, now=now, warn_days=warn_days, is_self=own, names=names) for n, own in rows]


class TailscaleKeyWatch:
    """The latest key states and the alerts raised. Thread-safe: the loop thread
    writes, request handlers read."""

    def __init__(self, read: Optional[Reader] = None, store: Optional[ResourceStore] = None,
                 send: Optional[resource_alert.Sender] = None,
                 raises_alerts: Callable[[], bool] = config_write.is_write_host) -> None:
        self._lock = threading.Lock()
        self._read = read
        self._store = store or ResourceStore()
        self._send = send
        self._raises_alerts = raises_alerts
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._peers: List[Dict[str, Any]] = []
            self._reason: Optional[str] = "not read yet"
            self._sampled_at: Optional[float] = None
            self._alerts: Deque[Dict[str, Any]] = deque(maxlen=_MAX_ALERTS)
            self._cfg: Dict[str, Any] = settings.DEFAULTS["tailscale_keys"]

    def configure(self, cfg: Dict[str, Any]) -> None:
        with self._lock:
            self._cfg = cfg["tailscale_keys"]

    def tick(self, cfg: Optional[Dict[str, Any]] = None, now: Optional[float] = None) -> Dict[str, Any]:
        """Read, judge and alert once. Blocking: run it in a thread."""
        full = cfg or settings.load()
        cfg, now = full["tailscale_keys"], time.time() if now is None else now
        raw, error = (self._read or read_status)()
        peers: List[Dict[str, Any]] = []
        if raw is not None:
            try:
                peers = judge(raw, now=now, warn_days=float(cfg["warn_days"]), names=_fleet_names())
            except ValueError as exc:
                error = "tailscale status was not JSON" if isinstance(exc, json.JSONDecodeError) else str(exc)
        with self._lock:
            self._cfg, self._sampled_at, self._reason = cfg, now, error
            # A failed read keeps the known nodes so each one reads unknown, not absent.
            self._peers = peers if error is None else self._peers
        if error is not None:
            logger.info("ℹ️ tailscale key watch: not confirmed: %s", error)
        elif self._raises_alerts():
            transport = {**full["resource"]["alert"], **cfg["alert"]}
            for peer in peers:
                if peer["state"] in ("warning", "critical"):
                    self._alert(peer, transport, now)
        return self.block(now)

    def _alert(self, peer: Dict[str, Any], transport: Dict[str, Any], now: float) -> None:
        """Raise ``peer``'s alert once; a delivery that is off or failed is tried again on later reads."""
        key = f"tailscale_key:{peer['id']}:{peer['state']}:{peer['expires_at']}"
        try:
            seen = self._store.alert_state(key)
            if seen["last_sent"] is not None or (seen["last_attempt"] is not None and not transport["enabled"]):
                return
            text = f"{peer['reason']}. {peer['fix']}."
            # Recorded before sending: if the state cannot be saved, nothing is sent that would repeat.
            self._store.record_alert(key, ts=now, sent=False, error="delivery off")
            delivery, error = "off", None
            if transport["enabled"]:
                sent, error = (self._send or resource_alert.send_via_notify_script)(text, transport)
                self._store.record_alert(key, ts=now, sent=sent, error=error)
                delivery = "sent" if sent else "failed"
        except (sqlite3.Error, OSError) as exc:
            logger.warning("⚠️ tailscale key watch: alert state not available, alert held back: %s", exc)
            return
        if delivery == "failed":
            logger.warning("⚠️ tailscale key watch: alert NOT delivered (%s): %s", error, peer["reason"])
        if seen["last_attempt"] is not None and delivery != "sent":
            return
        logger.warning("🚨 tailscale key watch: %s: %s", peer["state"], text)
        with self._lock:
            self._alerts.append({"ts": now, "state": peer["state"], "name": peer["name"], "reason": peer["reason"],
                                 "fix": peer["fix"], "delivery": delivery})

    def block(self, now: Optional[float] = None) -> Dict[str, Any]:
        """The ``tailscale_keys`` health block; every state is ``unknown`` when the last read failed or is stale."""
        now = time.time() if now is None else now
        with self._lock:
            cfg, reason, sampled_at = self._cfg, self._reason, self._sampled_at
            peers, alerts = [dict(p) for p in self._peers], list(self._alerts)
        enabled = bool(cfg.get("enabled", True))
        if not enabled:
            reason = "watch is off"
        elif (reason is None and sampled_at is not None
              and now - sampled_at > float(cfg["interval_s"]) * float(cfg["stale_after_intervals"])):
            reason = "last read is stale"
        if reason is not None:
            for peer in peers:
                peer.update(state="unknown", days_left=None, reason=f"{peer['name']}: {reason}", fix=None)
        state = "unknown" if reason is not None else max((p["state"] for p in peers), key=_RANK.__getitem__)
        return {"enabled": enabled, "state": state, "reason": reason, "sampled_at": sampled_at,
                "warn_days": cfg["warn_days"], "peers": peers, "alerts": alerts}


WATCH = TailscaleKeyWatch()


async def run_loop() -> None:
    """Read forever on the configured cadence; never raises out of a tick."""

    def _log(block: Dict[str, Any], first: bool) -> None:
        (logger.info if first else logger.debug)("ℹ️ tailscale key watch: %s, %d nodes", block["state"],
                                                  len(block["peers"]))

    await periodic.run_periodic(
        "tailscale key watch", load_cfg=settings.load, tick=WATCH.tick,
        interval_of=lambda c: c["tailscale_keys"]["interval_s"], floor_s=60.0,
        enabled_of=lambda c: c["tailscale_keys"].get("enabled", True),
        boot_delay_of=lambda c: c["tailscale_keys"]["boot_delay_s"],
        disabled_in="config/health_watch.json", on_loaded=WATCH.configure, on_result=_log)
