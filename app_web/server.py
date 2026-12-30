"""FastAPI sub-app for /admin — three-tab control panel for the hub.

Mounted into the main hub's FastAPI app at /admin. Built as a sub-app
rather than a sibling uvicorn so there is only one Python process and
one port (:8000) for the whole stack.

Static-asset cache busting:
  * ``.js`` / ``.css`` get ``?v=<8-hex content hash>``, ``Cache-Control:
    public, max-age=31536000, immutable``
  * ``.webmanifest`` / ``.png`` / ``.ico`` get a day of cache
  * ``index.html`` itself is ``no-cache, must-revalidate`` so the page
    always picks up the latest hashed asset URLs after a deploy
  * responses are gzipped by the parent hub's ``StreamSafeGZipMiddleware``
"""

from __future__ import annotations

import logging
import mimetypes
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Dict, Optional

from fastapi import APIRouter, FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.types import Scope

from app_web.routers import auth, code_usage, data_structure, hub, misc, version
from app_web.routers.catalog import glossary, models, playground, roles, startup_profile
from app_web.routers.fleet import (
    fleet_maintenance,
    fleet_placement,
    hosts,
    machine_actions,
    machines,
)
from app_web.routers.ops import diagnostics, install, services, telemetry, worker_pools
from src.request_timing import RequestTimingMiddleware
from src.routes.security_headers import SecurityHeadersMiddleware
from src.runtime_data import runtime_data_dir, runtime_db_path
from src.security_routes import security_router
from src.self_restart import TRAY_RESTART, RestartTarget, restart_router
from src.static_versioning import (
    compute_asset_hashes,
    fleet_hash_of,
    rewrite_js_imports,
)
from src.usage_log import usage_router
from src.webapp_config import WebappConfig, WebappConfigError, load_webapp_config

from .js_bundle import BUNDLE_DIR, JsBundleHost
from .middleware import (
    BearerTokenMiddleware,
    admin_token_from_state,
    require_authenticated,
)
from .routers._helpers import STATIC_DIR

_log = logging.getLogger(__name__)

_LONG_CACHE = "public, max-age=31536000, immutable"
_DAY_CACHE = "public, max-age=86400"
_HASHED_SUFFIXES = {".js", ".css"}
_DAY_CACHE_SUFFIXES = {".webmanifest", ".png", ".ico", ".svg"}


# static-mount-exempt: this repo's own static mount; moving it to static_mount.py is its own change
class _VersionedStatic(StaticFiles):
    """Static mount that stamps Cache-Control + rewrites JS imports.

    JS files get their ``import './foo.js'`` calls rewritten to
    ``import './foo.js?v=<hash>'`` at serve time. Hashed assets get
    a year-long immutable cache; icons and manifest get a day; anything
    else falls back to defaults.
    """

    def __init__(self, *, directory: str, asset_hashes: Dict[str, str]) -> None:
        super().__init__(directory=directory)
        self._asset_hashes = asset_hashes

    def file_response(
        self,
        full_path: os.PathLike,
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        path = Path(full_path)
        suffix = path.suffix.lower()

        if suffix == ".js":
            try:
                body = path.read_text(encoding="utf-8")
            except OSError:
                return super().file_response(full_path, stat_result, scope, status_code)
            try:
                rel_parent = path.resolve().relative_to(STATIC_DIR.resolve()).parent
            except ValueError:
                rel_parent = Path(".")
            from_dir = "" if rel_parent == Path(".") else rel_parent.as_posix()
            rewritten = rewrite_js_imports(body, self._asset_hashes, from_dir)
            media_type, _ = mimetypes.guess_type(str(path))
            return Response(
                content=rewritten,
                status_code=status_code,
                media_type=media_type or "text/javascript",
                headers={"Cache-Control": _LONG_CACHE},
            )

        response = super().file_response(full_path, stat_result, scope, status_code)
        if suffix in _HASHED_SUFFIXES:
            response.headers["Cache-Control"] = _LONG_CACHE
        elif suffix in _DAY_CACHE_SUFFIXES:
            response.headers["Cache-Control"] = _DAY_CACHE
        return response


@asynccontextmanager
async def _lifespan(app: FastAPI):
    yield


def _load_admin_webapp_config() -> Optional[WebappConfig]:
    """The sub-app's config, or ``None`` when it can't be loaded.

    The sub-app still mounts so loopback keeps its admin UI, but ``None`` is
    unknown, not defaults: the bearer gate admits loopback callers
    only (no token, no ``extra_allowlist`` to match), and the routers that
    read the config answer 503 ``webapp config could not be loaded``.
    """
    try:
        return load_webapp_config()
    except WebappConfigError as exc:
        _log.warning(
            "⚠️ could not load webapp_config for /admin (%s); non-loopback "
            "callers are refused and login reports it until a restart",
            exc,
        )
        return None


def _js_bundle_enabled() -> bool:
    """False when ``LLM_HUB_JS_BUNDLE=0``: the unit suite builds many apps and none needs esbuild."""
    return os.environ.get("LLM_HUB_JS_BUNDLE", "1") != "0"


def _wire_js_bundle(app: FastAPI) -> None:
    """Build the ES-module bundle in the background and serve its files under ``/static/js-bundle/``."""
    app.state.js_bundle = JsBundleHost(
        STATIC_DIR,
        runtime_data_dir("local-llm-hub") / "js-bundle",
        app.state.asset_fleet_hash,
        url_prefix="/admin/static/",
    )
    if _js_bundle_enabled():
        app.state.js_bundle.start()

    @app.get(f"/static/{BUNDLE_DIR}/{{name}}", include_in_schema=False)
    def js_bundle_file(name: str) -> Response:
        hit = app.state.js_bundle.file(name)
        if hit is None:
            return Response(status_code=404)
        return Response(hit[0], media_type=hit[1], headers={"Cache-Control": _LONG_CACHE})


def _startup_update_check_enabled() -> bool:
    """False when ``LLM_HUB_STARTUP_UPDATE_CHECK=0``: the suites boot many hubs and none should fetch the remote."""
    return os.environ.get("LLM_HUB_STARTUP_UPDATE_CHECK", "1") != "0"


def start_startup_update_check(app: FastAPI) -> None:
    """Start the sub-app's once-per-start update check, on a background thread.

    The hub calls this from its own startup event: Starlette does not run a mounted
    sub-app's lifespan or router startup handlers, so without this the check would
    read ``not-started`` for the life of the process.
    """
    if not _startup_update_check_enabled():
        _log.info("ℹ️ startup update check skipped (LLM_HUB_STARTUP_UPDATE_CHECK=0)")
        return
    for hook in getattr(app.state, "startup_update_hooks", ()):
        hook()


def _security_router_for(app: FastAPI) -> APIRouter:
    """Settings → Security → Password.

    Every login reads the stored hash, so a new password applies at once and no restart
    is ever needed; the old plaintext value still signs in until the first hash is stored.
    """
    return security_router(
        guard=require_authenticated,
        restart_needed=lambda: False,
        legacy=lambda: app.state.webapp_config.auth_password if app.state.webapp_config else "",
    )


def _restart_router() -> APIRouter:
    """The build readout's restart sheet: it runs this repo's own `tray.bat --restart`
    (which restarts the hub too), behind the same bearer gate as the sub-app's other routes."""
    return restart_router(
        targets=[RestartTarget("app", "Restart app", TRAY_RESTART)],
        status_dir=runtime_data_dir("local-llm-hub") / "restart",
        guard=require_authenticated,
        startup_target="app",
    )


def create_app() -> FastAPI:
    webapp_cfg = _load_admin_webapp_config()

    auth.ensure_log_handler()

    app = FastAPI(
        title="Local LLM Hub — admin",
        version="0.1.0",
        lifespan=_lifespan,
        # Hide swagger for the sub-app — the parent hub still has its own
        # docs for the public /v1 surface; we don't want a duplicate.
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    app.add_middleware(
        BearerTokenMiddleware,
        get_token=lambda: admin_token_from_state(app.state),
    )
    # Added last so it wraps the auth layer too: Server-Timing and the slow-request
    # line then cover a request's whole stay. The sub-app sees the full mounted path.
    app.add_middleware(RequestTimingMiddleware, timed_prefix="/admin/api/")
    app.add_middleware(SecurityHeadersMiddleware)  # unmounted runs (tests, standalone) have no hub layer around it

    app.state.webapp_config = webapp_cfg
    app.state.login_lockout = auth.build_lockout()

    asset_hashes = compute_asset_hashes(STATIC_DIR)
    app.state.asset_hashes = asset_hashes
    app.state.asset_fleet_hash = fleet_hash_of(asset_hashes)
    if asset_hashes:
        _log.info(
            "ℹ️ /admin assets stamped at fleet hash %s (%d files)",
            app.state.asset_fleet_hash,
            len(asset_hashes),
        )

    # Before the /static mount, which would claim every path under it.
    _wire_js_bundle(app)

    if STATIC_DIR.exists():
        app.mount(
            "/static",
            _VersionedStatic(directory=str(STATIC_DIR), asset_hashes=asset_hashes),
            name="static",
        )

    app.include_router(misc.router)
    app.include_router(version.router)
    app.include_router(auth.router)
    app.include_router(hub.router)
    app.include_router(install.router)
    app.include_router(models.router)
    app.include_router(startup_profile.router)
    app.include_router(fleet_placement.router)
    app.include_router(fleet_maintenance.router)
    app.include_router(roles.router)
    app.include_router(glossary.router)
    app.include_router(playground.router)
    app.include_router(services.router)
    app.include_router(hosts.router)
    app.include_router(machine_actions.router)
    app.include_router(machines.router)
    app.include_router(diagnostics.router)
    app.include_router(worker_pools.router)
    app.include_router(telemetry.router)
    app.include_router(code_usage.router, prefix="/api/code")
    # Local-only view/tap log. No router dependency: the whole sub-app
    # already sits behind the bearer gate, so a phone must present the token.
    app.state.usage_db_path = runtime_db_path(
        "local-llm-hub", "usage.sqlite3", env_var="LLM_HUB_USAGE_DB_PATH", create=True,
    )
    app.include_router(usage_router(app.state.usage_db_path))
    app.include_router(data_structure.router)
    app.include_router(_security_router_for(app))
    restart = _restart_router()
    app.include_router(restart)
    # A mounted sub-app never gets its own startup event, so the router's once-per-start
    # update check is held here for the hub's startup to run (`start_startup_update_check`).
    app.state.startup_update_hooks = list(restart.on_startup)

    return app
