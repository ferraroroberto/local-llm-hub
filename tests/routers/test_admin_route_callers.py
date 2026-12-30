"""Every ``/admin/api`` route has a caller, or says who it is for.

A route nothing calls is retired-feature residue that keeps being mounted,
probed, documented and maintained. The SPA is the usual caller, so a route
whose path never appears in ``app_web/static/`` must be listed below with the
non-SPA caller that justifies it. Adding a route with no caller fails here;
deleting the last caller of a listed route fails the stale-entry check.
"""

from __future__ import annotations

from fastapi.routing import APIRoute

from app_web import server as admin_server
from app_web.server import STATIC_DIR

# path -> who calls it when the SPA does not.
NON_SPA_CALLERS = {
    "/api/healthz": "liveness probe for the tray, launchers and the bearer-gate tests",
    "/api/hub/stop": "mac launchd / systemd control scripts (docs/operations/multi-host.md)",
    "/api/hub/restart": "tray restart recipe, mac launchd, backend_process",
    "/api/hub/requests/recent": "hub_log + peer hubs and fleet repos reading the request ring",
    "/api/hub/counters": "no known caller; hub_log only filters it from the access log (removal candidate)",
    "/api/usage/summary": "vendored usage-log router (src/usage_log.py); read over HTTP by operators",
    "/api/code/usage/history": "app-launcher's progress dashboard reading per-day, per-agent tokens (docs/clients/coding-agent-usage.md)",
    "/api/usage/time":"vendored usage-log router (src/usage_log.py); read over HTTP by operators",
    "/api/hub/errors/recent": "hub_log reading the error ring",
    "/api/telemetry/recent": "request-ring regression tests (the OBS ring contract)",
    "/api/machines/self": "machine_console self snapshot for peer hubs",
    "/api/machines/health": "app-launcher's machine-health display (docs/operations/health-watch.md)",
    "/api/machines/resources": "fleet health check's RAM, disk and stall read (docs/operations/health-watch.md)",
    "/api/machines/processes": "operators reading what runs and who owns it (docs/operations/health-watch.md)",
    "/api/machines/flags": "operators reading which processes look stuck, runaway or orphaned (docs/operations/health-watch.md)",
    "/api/machines/docker-wsl": "operators reading Docker's and WSL's health (docs/operations/health-watch.md)",
    "/api/machines/actions": "operators and the fleet connector reading what was done (docs/operations/machine-actions.md)",
    "/api/machines/actions/dry-run": "operators and the fleet connector (docs/operations/machine-actions.md)",
    "/api/machines/actions/run": "operators and the fleet connector (docs/operations/machine-actions.md)",
    "/api/machines/hygiene": "operators reading what a cleanup would remove (docs/operations/health-watch.md)",
    "/api/machines/report": "operators reading the machine's resources in one answer (docs/operations/health-watch.md)",
    "/api/fleet-maintenance": "fleet-maintenance CLI and peer hubs (docs/operations/fleet-maintenance.md)",
    "/api/fleet-maintenance/{host_id}": "fleet-maintenance CLI and peer hubs (docs/operations/fleet-maintenance.md)",
    "/api/fleet-placement/reconcile": "operator/CLI-triggered reconcile (docs/operations/multi-host.md)",
    "/api/diagnostics/ingest": "external diagnostics reporters (docs/operations/diagnostics.md)",
    "/api/diagnostics/lanes/history": "operators and agents reading one lane's timeline (docs/operations/lane-load.md)",
    "/api/aliases": "journal skill and voice transcriber reading the shared alias file (docs/audio/whisper-asr.md)",
}


def _spa_source() -> str:
    return "\n".join(
        p.read_text(encoding="utf-8", errors="replace")
        for p in STATIC_DIR.rglob("*")
        if p.suffix in {".js", ".html"}
    )


def _api_paths() -> set[str]:
    app = admin_server.create_app()
    paths: set[str] = set()
    for route in app.routes:
        # FastAPI >= 0.16x keeps each include_router() as one wrapper and
        # resolves its routes (prefix applied) on demand, so app.routes no
        # longer lists the APIRoutes themselves.
        resolve = getattr(route, "effective_route_contexts", None)
        for r in resolve() if resolve else [route]:
            if isinstance(getattr(r, "original_route", r), APIRoute) and (r.path or "").startswith("/api/"):
                paths.add(r.path)
    # An empty or tiny table would report every NON_SPA_CALLERS entry as stale
    # and make the orphan check pass vacuously; fail on the enumeration itself.
    assert "/api/healthz" in paths and len(paths) >= len(NON_SPA_CALLERS), (
        f"could not enumerate the admin routes (got {len(paths)}); "
        "the installed FastAPI changed how app.routes exposes included routers"
    )
    return paths


def _called_by_spa(path: str, spa: str) -> bool:
    # A templated segment ({id}) is concatenated in JS, so match the literal
    # prefix before it.
    return "/admin" + path.split("{")[0].rstrip("/") in spa


def test_every_admin_route_has_a_spa_caller_or_a_listed_one():
    spa = _spa_source()
    orphans = sorted(
        p for p in _api_paths() if not _called_by_spa(p, spa) and p not in NON_SPA_CALLERS
    )
    assert not orphans, (
        "no SPA caller and not in NON_SPA_CALLERS — delete the route or name its caller: "
        f"{orphans}"
    )


def test_non_spa_caller_entries_are_not_stale():
    spa = _spa_source()
    paths = _api_paths()
    stale = sorted(
        p for p in NON_SPA_CALLERS if p not in paths or _called_by_spa(p, spa)
    )
    assert not stale, f"route gone or now called by the SPA — drop from NON_SPA_CALLERS: {stale}"
