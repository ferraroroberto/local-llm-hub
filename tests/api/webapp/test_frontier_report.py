"""Admin frontier-report route tests."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app_web import server as admin_server
from app_web.routers import misc
from src.webapp_config import WebappConfig


def _client_with_frontier(tmp_path, monkeypatch, token: str = "") -> TestClient:
    runs_dir = tmp_path / "runs"
    latest_file = runs_dir / "LATEST"
    monkeypatch.setattr(misc, "FRONTIER_RUNS_DIR", runs_dir)
    monkeypatch.setattr(misc, "FRONTIER_LATEST_FILE", latest_file)

    app = admin_server.create_app()
    app.state.webapp_config = WebappConfig(auth_token=token)
    return TestClient(app)


def test_frontier_report_serves_latest_run(tmp_path, monkeypatch):
    client = _client_with_frontier(tmp_path, monkeypatch)
    run_dir = tmp_path / "runs" / "2026-05-10"
    run_dir.mkdir(parents=True)
    (tmp_path / "runs" / "LATEST").write_text("2026-05-10\n", encoding="utf-8")
    (run_dir / "frontier.html").write_text("<html>frontier ok</html>", encoding="utf-8")

    response = client.get("/frontier")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "frontier ok" in response.text


def test_frontier_report_missing_latest_is_clear_404(tmp_path, monkeypatch):
    client = _client_with_frontier(tmp_path, monkeypatch)

    response = client.get("/frontier")

    assert response.status_code == 404
    assert response.json()["detail"] == "No frontier report has been generated yet"


def test_frontier_report_keeps_proxy_auth_enforcement(tmp_path, monkeypatch):
    client = _client_with_frontier(tmp_path, monkeypatch, token="secret-token")
    run_dir = tmp_path / "runs" / "2026-05-10"
    run_dir.mkdir(parents=True)
    (tmp_path / "runs" / "LATEST").write_text("2026-05-10\n", encoding="utf-8")
    (run_dir / "frontier.html").write_text("<html>frontier ok</html>", encoding="utf-8")

    denied = client.get("/frontier", headers={"x-forwarded-for": "192.168.1.50"})
    in_url = client.get("/frontier?token=secret-token", headers={"x-forwarded-for": "192.168.1.50"})
    allowed = client.get(
        "/frontier",
        headers={"x-forwarded-for": "192.168.1.50", "Authorization": "Bearer secret-token"},
    )

    assert denied.status_code == 401
    assert denied.json()["detail"] == "missing or invalid bearer token"
    assert in_url.status_code == 401  # the token is not read from the URL
    assert allowed.status_code == 200
    assert "frontier ok" in allowed.text


def test_a_ticket_opens_the_report_once_from_a_remote_client(tmp_path, monkeypatch):
    """What the phone does: mint with the bearer header, then open a tab that has none."""
    admin = _client_with_frontier(tmp_path, monkeypatch, token="secret-token").app
    parent = FastAPI()
    parent.mount("/admin", admin)  # tickets are bound to the mounted path
    client = TestClient(parent)
    run_dir = tmp_path / "runs" / "2026-05-10"
    run_dir.mkdir(parents=True)
    (tmp_path / "runs" / "LATEST").write_text("2026-05-10\n", encoding="utf-8")
    (run_dir / "frontier.html").write_text("<html>frontier ok</html>", encoding="utf-8")
    remote = {"x-forwarded-for": "192.168.1.50"}

    minted = client.post(
        "/admin/api/auth/ticket",
        json={"paths": ["/admin/frontier"]},
        headers={**remote, "Authorization": "Bearer secret-token"},
    )
    url = f"/admin/frontier?ticket={minted.json()['tickets']['/admin/frontier']}"
    first = client.get(url, headers=remote)
    second = client.get(url, headers=remote)

    assert first.status_code == 200
    assert "frontier ok" in first.text
    assert second.status_code == 401


def test_latest_frontier_page_pins_the_babel_major():
    """The unpinned CDN build emits `import` statements and the page stays blank."""
    runs = Path(__file__).resolve().parents[3] / "docs" / "frontier" / "runs"
    latest = (runs / "LATEST").read_text(encoding="utf-8").strip()
    html = (runs / latest / "frontier.html").read_text(encoding="utf-8")

    assert re.search(r"unpkg\.com/@babel/standalone@7(\.\d+)*/", html)


def test_latest_frontier_page_cdn_scripts_carry_integrity():
    """Every CDN script pins an exact version and its SRI hash, so a swapped file never runs."""
    runs = Path(__file__).resolve().parents[3] / "docs" / "frontier" / "runs"
    latest = (runs / "LATEST").read_text(encoding="utf-8").strip()
    html = (runs / latest / "frontier.html").read_text(encoding="utf-8")

    tags = re.findall(r"<script[^>]*\bsrc=\"https://[^>]*>", html)
    assert tags
    for tag in tags:
        assert re.search(r'integrity="sha384-[A-Za-z0-9+/=]+"', tag), tag
        assert re.search(r"@\d+\.\d+\.\d+/", tag), tag
