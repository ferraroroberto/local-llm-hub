"""Settings → Security → Password: set a password from the page, then sign in with it.

Every value here is made up. ``APP_PASSWORD_FILE`` points at a temp file so a run never
reads or writes the live ``config/app_password.json``.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app_web import server as admin_server
from src import password
from src.webapp_config import WebappConfig

PATH = "/api/security/password"
NEW = "correct horse 9"
_REMOTE = {"X-Forwarded-For": "203.0.113.5"}  # a caller that is not this PC


@pytest.fixture
def client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setenv(password.ENV_VAR, str(tmp_path / "app_password.json"))
    app = admin_server.create_app()
    app.state.webapp_config = WebappConfig(auth_password="old-plaintext", auth_token="tok-abc")
    return TestClient(app)


def test_the_row_reads_a_legacy_password_as_set(client):
    assert client.get(PATH).json() == {"configured": True}


def test_the_row_reads_no_password_as_not_set(client):
    client.app.state.webapp_config = WebappConfig(auth_token="tok-abc")
    assert client.get(PATH).json() == {"configured": False}


def test_a_saved_password_signs_in_at_once_and_needs_no_restart(client):
    saved = client.post(PATH, json={"password": NEW})
    assert saved.status_code == 200
    assert saved.json() == {"restart_needed": False, "access_token_created": False}
    assert NEW not in saved.text

    # The same checker the login route and the terminal setter use accepts it.
    assert password.check_password(NEW)
    assert client.post("/api/login", json={"password": NEW}).json() == {"token": "tok-abc"}
    assert client.post("/api/login", json={"password": "old-plaintext"}).status_code == 401
    assert client.get(PATH).json() == {"configured": True}


def test_a_remote_caller_without_the_token_cannot_set_it(client):
    refused = client.post(PATH, json={"password": NEW}, headers=_REMOTE)
    assert refused.status_code == 401
    assert not password.check_password(NEW)


def test_a_remote_caller_with_the_token_can_set_it(client):
    headers = {**_REMOTE, "Authorization": "Bearer tok-abc"}
    assert client.post(PATH, json={"password": NEW}, headers=headers).status_code == 200
    assert password.check_password(NEW)


def test_an_empty_password_is_refused_and_stores_nothing(client):
    assert client.post(PATH, json={"password": ""}).status_code == 422
    assert not password.check_password("")
    assert client.post("/api/login", json={"password": "old-plaintext"}).status_code == 200


def test_a_write_not_declared_json_is_refused(client):
    refused = client.post(PATH, content=f'{{"password": "{NEW}"}}', headers={"Content-Type": "text/plain"})
    assert refused.status_code == 415
    assert not password.check_password(NEW)
