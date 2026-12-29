"""The build readout's restart route is mounted on the /admin sub-app behind the bearer gate.

``src/self_restart.py`` is vendored verbatim and tested in project-scaffolding; this covers the
app-side wiring. No test posts a same-origin restart through the real app, because that would run
the real ``tray.bat --restart``.
"""

from __future__ import annotations

import os
from pathlib import Path

from tests._hub_host import HUB_HOST

os.environ.setdefault("LOCAL_LLM_HUB_HOST", HUB_HOST)

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app_web import server as admin_server
from app_web.middleware import require_authenticated
from src.self_restart import TRAY_RESTART, RestartTarget, restart_router
from src.webapp_config import WebappConfig

_PROXY_HEADERS = {"X-Forwarded-For": "203.0.113.5"}  # forces is_loopback=False
TOKEN = "secret123"
ORIGIN = {"Origin": "http://testserver"}
ROOT = Path(__file__).resolve().parents[2]


def _admin_client(token: str = TOKEN) -> TestClient:
    app = admin_server.create_app()
    app.state.webapp_config = WebappConfig(auth_token=token)
    return TestClient(app)


def test_the_app_declares_the_tray_recipe_as_its_only_target():
    res = _admin_client().get("/api/restart")  # loopback: no token needed
    assert res.status_code == 200
    assert [t["id"] for t in res.json()["targets"]] == ["app"]


def test_a_remote_caller_without_the_token_cannot_read_or_start_a_restart():
    client = _admin_client()
    assert client.get("/api/restart", headers=_PROXY_HEADERS).status_code == 401
    res = client.post("/api/restart", json={"target": "app"}, headers={**_PROXY_HEADERS, **ORIGIN})
    assert res.status_code == 401


def test_a_cross_origin_post_is_refused_even_with_the_token():
    res = _admin_client().post(
        "/api/restart", json={"target": "app"},
        headers={**_PROXY_HEADERS, "Authorization": f"Bearer {TOKEN}", "Origin": "https://elsewhere.example"},
    )
    assert res.status_code == 403


def test_the_route_refuses_when_the_middleware_is_missing(tmp_path: Path):
    bare = FastAPI()
    bare.include_router(restart_router(
        targets=[RestartTarget("app", "Restart app", TRAY_RESTART)],
        status_dir=tmp_path / "restart", guard=require_authenticated, root=tmp_path,
        spawn=lambda spec, root: pytest.fail("a restart started without auth"),
    ))
    res = TestClient(bare).post("/api/restart", json={"target": "app"}, headers=ORIGIN)
    assert res.status_code == 401


def test_the_recipe_runs_the_repos_own_tray_bat():
    assert TRAY_RESTART[-2:] == (".\\tray.bat", "--restart")
    assert (ROOT / "tray.bat").is_file()


def test_the_sheet_is_wired_to_the_update_routes_the_admin_app_serves():
    # The vendored sheet defaults to /api/restart/{check,pull}; the SPA must name the /admin
    # spellings, and each must resolve on the sub-app (a missing route is 404, a guarded one 401).
    main_js = (admin_server.STATIC_DIR / "main.js").read_text(encoding="utf-8")
    client = _admin_client()
    for option, path in (("checkEndpoint", "/api/restart/check"), ("pullEndpoint", "/api/restart/pull")):
        assert f"{option}: '/admin{path}'" in main_js
        res = client.post(path, headers={**_PROXY_HEADERS, **ORIGIN})
        assert res.status_code == 401, f"{path} is not mounted behind the bearer gate"


def test_the_startup_check_and_the_auto_update_setting_are_served_behind_the_gate():
    client = _admin_client()
    for path in ("/api/restart/startup-check", "/api/restart/auto-update"):
        assert client.get(path, headers=_PROXY_HEADERS).status_code == 401, f"{path} is open"
    # A sub-app built alone never ran its startup, so the check is its own state, never in sync.
    assert client.get("/api/restart/startup-check").json() == {"state": "not-started", "target": "app"}
    posted = client.post("/api/restart/auto-update", json={"enabled": True}, headers={**_PROXY_HEADERS, **ORIGIN})
    assert posted.status_code == 401


def test_the_spa_loads_the_startup_toast_and_the_settings_row():
    static = admin_server.STATIC_DIR
    main_js = (static / "main.js").read_text(encoding="utf-8")
    index = (static / "index.html").read_text(encoding="utf-8")
    assert "initStartupUpdate(" in main_js and "'/admin/api/restart/startup-check'" in main_js
    assert "bindAutoUpdate(" in main_js and "'/admin/api/restart/auto-update'" in main_js
    assert 'id="autoUpdateRow"' in index and "_vendored/shell/auto-update/auto-update.css" in index


def test_the_sub_apps_update_check_starts_only_when_enabled(monkeypatch: pytest.MonkeyPatch):
    app = admin_server.create_app()
    assert app.state.startup_update_hooks, "the router's startup check is not held for the hub to run"
    started: list[str] = []
    app.state.startup_update_hooks = [lambda: started.append("started")]
    monkeypatch.setenv("LLM_HUB_STARTUP_UPDATE_CHECK", "0")
    admin_server.start_startup_update_check(app)
    assert started == []
    monkeypatch.setenv("LLM_HUB_STARTUP_UPDATE_CHECK", "1")
    admin_server.start_startup_update_check(app)
    assert started == ["started"]


def test_the_hub_fires_the_mounted_sub_apps_update_check_at_its_own_startup(monkeypatch: pytest.MonkeyPatch):
    # Starlette gives a mounted sub-app no startup event, so the hub's own startup must start it.
    import src.server as hub_server

    assert hub_server._start_admin_update_check in hub_server.app.router.on_startup
    seen: list[FastAPI] = []
    monkeypatch.setattr(admin_server, "start_startup_update_check", seen.append)
    hub_server._start_admin_update_check()
    assert len(seen) == 1 and seen[0].title == "Local LLM Hub — admin"
