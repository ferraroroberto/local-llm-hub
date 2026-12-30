"""The resource report: what the health and resource watches already hold, in one answer.

Assembled from memory, so it takes no reading of its own. Each section carries its
own ``state``: ``ok``, ``unknown`` (not read, or the sample is stale, and then no
value is given), or the watch's own word for a reading the platform withholds or
does not have (``denied``, ``unsupported``).
"""

from __future__ import annotations

from typing import Any, Dict, Optional

_POOL_KEYS = ("paged_pool_mb", "paged_pool_percent", "nonpaged_pool_mb", "nonpaged_pool_percent")
_COMMIT_KEYS = ("commit_gb", "commit_limit_gb", "commit_percent")


def _from_health(health: Dict[str, Any], probe: str, keys: tuple) -> Dict[str, Any]:
    """The ``keys`` one health probe read, or its state alone."""
    state = health["coverage"].get(probe, "unknown") if health["fresh"] else "unknown"
    if state == "failed":  # state-literal-exempt: one probe's reading from health/sampler.py, re-read every sample, never a lifecycle
        state = "unknown"
    if state != "ok":
        return {"state": state}
    return {"state": "ok", **{key: health["system"].get(key) for key in keys}}


def _section(row: Optional[Dict[str, Any]], fresh: bool) -> Dict[str, Any]:
    if not fresh or not row or row.get("state") != "ok":
        return {"state": "unknown"}
    return dict(row)


def build(health: Dict[str, Any], resources: Dict[str, Any]) -> Dict[str, Any]:
    """The report from ``HealthWatch.current()`` and ``ResourceWatch.current()``."""
    fresh = resources["fresh"]
    drives: Dict[str, Any] = {"state": "unknown", "volumes": None}
    if fresh and resources["drives_state"] == "ok":
        volumes = [{"drive": d["drive"], "state": d["free_state"], "free_gb": d["free_gb"], "total_gb": d["total_gb"]}
                   for d in resources["drives"]]
        read = bool(volumes) and all(v["state"] == "ok" for v in volumes)
        drives = {"state": "ok" if read else "unknown", "volumes": volumes}
    processes_read = health["fresh"] and health["coverage"].get("processes") == "ok"
    return {
        "verdict": health["verdict"], "reason": health["reason"],
        "sampled_at": {"health": health["sampled_at"], "resources": resources["sampled_at"]},
        "ram": _section(resources["ram"], fresh),
        "cpu": _section(resources["cpu"], fresh),
        "commit": _from_health(health, "performance", _COMMIT_KEYS),
        "kernel_pools": _from_health(health, "performance", _POOL_KEYS),
        "drives": drives,
        "offenders": {"state": "ok", "by_metric": health["offenders"]} if processes_read
        else {"state": "unknown", "by_metric": None},
    }
