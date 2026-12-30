"""The on-demand ``/api/machines`` reads (processes, report, flags, docker-wsl, hygiene): shape and access."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app_web import server as admin_server
from src.concurrency.hot_snapshot import HotSnapshot
from src.health import hygiene
from src.health.probes import docker_wsl
from src.health.processes import process_flags, process_list
from src.webapp_config import WebappConfig

PATHS = ("/api/machines/processes", "/api/machines/report", "/api/machines/flags", "/api/machines/docker-wsl",
         "/api/machines/hygiene")


@pytest.fixture
def app(monkeypatch):
    async def build():
        return {"state": "ok", "reason": None, "sampled_at": 1.0, "processes": []}

    async def build_docker_wsl():
        return {"docker": {"state": "stopped"}, "wsl": {"state": "stopped"}}  # state-literal-exempt: a canned endpoint body, no lifecycle

    async def build_hygiene():
        return {"state": "ok", "tasks": []}

    monkeypatch.setattr(hygiene, "SNAPSHOT",
                        HotSnapshot("fake", build_hygiene, refresh_after_s=5.0, max_age_s=30.0))
    monkeypatch.setattr(process_list, "SNAPSHOT", HotSnapshot("fake", build, refresh_after_s=5.0, max_age_s=30.0))
    monkeypatch.setattr(docker_wsl, "SNAPSHOT",
                        HotSnapshot("fake", build_docker_wsl, refresh_after_s=5.0, max_age_s=30.0))
    monkeypatch.setattr(process_flags, "read_context", lambda: process_flags.Context(windows=False))
    app = admin_server.create_app()
    app.state.webapp_config = WebappConfig(auth_token="secret123")
    return app


@pytest.mark.parametrize("path", PATHS)
def test_a_remote_call_needs_the_token(app, path):
    remote = TestClient(app, client=("198.51.100.9", 50000))
    assert remote.get(path).status_code == 401
    assert remote.get(path, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert remote.get(path, headers={"Authorization": "Bearer secret123"}).status_code == 200
    proxied = TestClient(app).get(path, headers={"X-Forwarded-For": "203.0.113.5"})
    assert proxied.status_code == 401


def test_a_local_call_gets_every_answer_with_the_machine_id(app):
    local = TestClient(app)
    processes, report, flags, docker_wsl_body, hygiene_body = (local.get(path).json() for path in PATHS)
    assert processes["host_id"] and processes["age_s"] >= 0
    assert flags["host_id"] == docker_wsl_body["host_id"] == processes["host_id"]
    assert flags["flagged"] == [] and flags["checks"]["orphaned"]["state"] == "unsupported"
    assert docker_wsl_body["docker"]["state"] == "stopped" and docker_wsl_body["age_s"] >= 0
    assert hygiene_body["host_id"] == processes["host_id"] and hygiene_body["tasks"] == []
    assert report["host_id"] == processes["host_id"] and report["ram"]["state"] in ("ok", "unknown")
