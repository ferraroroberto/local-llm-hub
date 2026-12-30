"""The resident health-watch loop, its rolling history and its alerts.

One sample every ``interval_s`` (10 min by default), taken and judged in a
worker thread so the event loop never waits on it. The alert is the hub log:
a warning when the verdict enters ``act`` and an info line when it leaves,
once each per episode, and the last few are kept for the endpoint so the
launcher can show them.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, Optional

from src.health import classifier, sampler, settings
from src.health.core import periodic
from src.health.ports import port_label, port_watch
from src.health.probes import docker_disk
from src.health.processes import process_history
from src.health.resources import resource_watch

logger = logging.getLogger(__name__)

_MAX_ALERTS = 20
# The slow sample's port findings, replaced by the port watch's fresher ones while it runs.
_SLOW_PORT_METRICS = ("tcp_time_wait", "ephemeral_ports_percent")


class HealthWatch:
    """History + latest verdict for this machine. Thread-safe: the sampler
    thread writes, the request handlers read."""

    def __init__(self, label_of: classifier.LabelOf = port_label.process_label) -> None:
        self._label_of = label_of
        self._lock = threading.Lock()
        self._history: Deque[Dict[str, Any]] = deque()
        self._verdict: Optional[Dict[str, Any]] = None
        self._cfg: Dict[str, Any] = settings.DEFAULTS
        self._alerts: Deque[Dict[str, Any]] = deque(maxlen=_MAX_ALERTS)
        self._in_act = False

    def reset(self) -> None:
        with self._lock:
            self._history.clear()
            self._verdict = None
            self._alerts.clear()
            self._in_act = False
            self._cfg = settings.DEFAULTS

    def configure(self, cfg: Dict[str, Any]) -> None:
        with self._lock:
            self._cfg = cfg

    def record(self, sample: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
        """Add one sample, re-judge, and alert on a move into or out of ``act``.
        Blocking: judging reads the memory offenders to label them."""
        cutoff = sample["ts"] - float(cfg["history_hours"]) * 3600
        with self._lock:
            history = [s for s in (*self._history, sample) if s["ts"] >= cutoff]
        # Judged outside the lock: ``current`` takes it on the event loop and must not wait on process reads.
        verdict = classifier.classify(history, cfg, now=sample["ts"], label_of=self._label_of)
        with self._lock:
            self._cfg = cfg
            self._history = deque(history)
            self._verdict = verdict
        return self.refresh_alerts(now=sample["ts"])

    def refresh_alerts(self, now: Optional[float] = None) -> Dict[str, Any]:
        """Re-judge with the latest port findings and alert on a move into or out of
        ``act``; the port watch calls it every port tick."""
        now = time.time() if now is None else now
        verdict = self.current(now)
        with self._lock:
            self._alert_on_transition(verdict, now)
        return verdict

    def _alert_on_transition(self, verdict: Dict[str, Any], now: float) -> None:
        if verdict["verdict"] == "act" and not self._in_act:
            self._in_act = True
            self._alerts.append({"ts": now, "kind": "act",
                                 "reason": verdict["reason"], "fix": verdict["fix"]})
            logger.warning("🚨 health watch: act: %s. Suggested: %s", verdict["reason"], verdict["fix"])
        elif verdict["verdict"] != "act" and self._in_act:
            self._in_act = False
            self._alerts.append({"ts": now, "kind": "cleared",
                                 "reason": verdict["reason"], "fix": None})
            logger.info("✅ health watch: cleared, now %s: %s", verdict["verdict"], verdict["reason"])

    def current(self, now: Optional[float] = None) -> Dict[str, Any]:
        """The latest verdict, turned ``unknown`` when it is missing or stale."""
        now = time.time() if now is None else now
        with self._lock:
            verdict, cfg = self._verdict, self._cfg
            history = list(self._history)
            alerts = list(self._alerts)
        fresh = False
        if verdict is None or not history:
            out = classifier.classify([], cfg, now)
        elif now - history[-1]["ts"] > float(cfg["interval_s"]) * float(cfg["stale_after_intervals"]):
            out = classifier.classify(history[-1:], cfg, now)
        else:
            out, fresh = dict(verdict), True
        ports = port_watch.WATCH.current(now)
        if ports is not None:
            out = classifier.merge(out, ports["findings"], _SLOW_PORT_METRICS if ports["fresh"] else ())
            out["offenders"] = {**out.get("offenders", {}), "ports": ports["offenders"]}
            out["ports"] = ports["block"]
        disks = resource_watch.WATCH.health_block(now)
        if disks is not None:
            out = classifier.merge(out, disks["findings"])
            out["disks"] = disks["block"]
        docker = docker_disk.WATCH.health_block(now)
        if docker is not None:
            out = classifier.merge(out, docker["findings"])
            out["docker_disk"] = docker["block"]
        out.update(fresh=fresh, enabled=bool(cfg.get("enabled", True)), interval_s=cfg["interval_s"],
                   samples=len(history), alerts=alerts)
        return out

    def card_summary(self) -> Dict[str, Any]:
        """The few fields the Machines card shows."""
        return card_fields(self.current())


def card_fields(verdict: Dict[str, Any]) -> Dict[str, Any]:
    """The few verdict fields a Machines row shows, from a full ``current()``
    payload: this machine's own, or the one a peer hub serves."""
    summary = {k: verdict[k] for k in ("verdict", "reason", "fix", "sampled_at", "enabled")}
    summary["findings"] = [
        {k: f.get(k) for k in ("level", "kind", "reason", "fix")} for f in verdict["findings"][:5]
    ]
    summary["disks"] = [
        {k: d.get(k) for k in ("disk", "drives", "state", "busy_percent", "queue", "read_ms", "write_ms")}
        for d in verdict.get("disks", [])
    ]
    return summary


WATCH = HealthWatch()


def sample_once(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Take one sample and record it. Blocking: run it in a thread."""
    cfg = cfg or settings.load()
    process_history.HISTORY.record(cfg)
    sample = sampler.take_sample(top_n=int(cfg["top_n"]), ignore=list(cfg["ignore_processes"]))
    return WATCH.record(sample, cfg)


async def run_loop() -> None:
    """Sample forever on the configured cadence; never raises out of a tick."""

    def _log(verdict: Dict[str, Any], first: bool) -> None:
        (logger.info if first else logger.debug)("ℹ️ health watch: %s (%s), sample took %s ms",
                                                  verdict["verdict"], verdict["reason"], verdict["sample_ms"])

    await periodic.run_periodic(
        "health watch", load_cfg=settings.load, tick=sample_once, interval_of=lambda c: c["interval_s"],
        floor_s=1.0, enabled_of=lambda c: c.get("enabled", True), boot_delay_of=lambda c: c["boot_delay_s"],
        disabled_in="config/health_watch.json", on_loaded=WATCH.configure, on_result=_log)
