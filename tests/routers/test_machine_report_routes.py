"""``/api/machines/processes`` and ``/api/machines/report``: shape and access."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app_web import server as admin_server
from src.concurrency.hot_snapshot import HotSnapshot
from src.health.processes import process_list
from src.webapp_config import WebappConfig

PATHS = ("/api/machines/processes", "/api/machines/report")


@pytest.fixture
def app(monkeypatch):
    async def build():
        return {"state": "ok", "processes": []}

    monkeypatch.setattr(process_list, "SNAPSHOT", HotSnapshot("fake", build, refresh_after_s=5.0, max_age_s=30.0))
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


def test_a_local_call_gets_both_answers_with_the_machine_id(app):
    local = TestClient(app)
    processes, report = (local.get(path).json() for path in PATHS)
    assert processes["host_id"] and processes["age_s"] >= 0
    assert report["host_id"] == processes["host_id"] and report["ram"]["state"] in ("ok", "unknown")
