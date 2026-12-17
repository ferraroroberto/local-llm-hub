"""Every hub response carries the browser hardening headers."""

from __future__ import annotations

import os

os.environ.setdefault("LOCAL_LLM_HUB_HOST", "tower")

from fastapi import FastAPI  # noqa: E402
from fastapi.responses import PlainTextResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src import server as server_mod  # noqa: E402
from src.routes.security_headers import SECURITY_HEADERS, SecurityHeadersMiddleware  # noqa: E402


def _assert_hardened(resp) -> None:
    for name, value in SECURITY_HEADERS:
        assert resp.headers.get(name) == value, name


def test_hub_routes_carry_headers() -> None:
    client = TestClient(server_mod.app)
    _assert_hardened(client.get("/health"))
    _assert_hardened(client.get("/admin/"))


def test_proxied_caller_gets_headers_too() -> None:
    client = TestClient(server_mod.app)
    resp = client.get("/v1/models", headers={"X-Forwarded-For": "203.0.113.9"})
    _assert_hardened(resp)


def test_route_header_wins_and_is_not_duplicated() -> None:
    app = FastAPI()

    @app.get("/x")
    def x() -> PlainTextResponse:
        return PlainTextResponse("ok", headers={"X-Frame-Options": "SAMEORIGIN"})

    app.add_middleware(SecurityHeadersMiddleware)
    resp = TestClient(app).get("/x")
    assert resp.headers.get_list("X-Frame-Options") == ["SAMEORIGIN"]
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
