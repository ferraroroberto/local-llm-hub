"""Single-use URL tickets: the only way a header-less URL (SSE, WebSocket) is admitted remotely.

The reusable bearer is never read from the query string. A page that cannot send
``Authorization`` asks the authenticated mint route for a ticket bound to the one path it is
about to open; the first presentation spends it. The admin sub-app is mounted at ``/admin``
here, as in the hub, so the paths a ticket is bound to are the real ones.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app_web import server as admin_server
from app_web.routers import machines as machines_router
from app_web.url_tickets import TICKET_TTL_SECONDS, TicketStore
from src.webapp_config import WebappConfig
from tests.security._security_contract import assert_ticket_single_use

# X-Forwarded-For makes the proxied-loopback check fire, so a token is actually required.
_REMOTE = {"X-Forwarded-For": "203.0.113.5"}
_TOKEN = "secret123"
_BEARER = {**_REMOTE, "Authorization": f"Bearer {_TOKEN}"}
_GET_PATH = "/admin/api/hub/status"
_WS_PATH = "/admin/api/machines/host-a/terminal"


@pytest.fixture(autouse=True)
def _never_dial_upstream(monkeypatch):
    async def _refuse(*_a, **_kw):
        return {"ok": False, "error": "stubbed in tests"}

    monkeypatch.setattr(machines_router.ssh_terminal, "create_ssh_session", _refuse)


@pytest.fixture
def client() -> TestClient:
    admin = admin_server.create_app()
    admin.state.webapp_config = WebappConfig(auth_token=_TOKEN)
    parent = FastAPI()
    parent.mount("/admin", admin)
    return TestClient(parent)


def _mint(client: TestClient, path: str, headers=_BEARER) -> str:
    res = client.post("/admin/api/auth/ticket", json={"paths": [path]}, headers=headers)
    assert res.status_code == 200, res.text
    return res.json()["tickets"][path]


def test_minting_needs_the_bearer(client):
    res = client.post("/admin/api/auth/ticket", json={"paths": [_GET_PATH]}, headers=_REMOTE)
    assert res.status_code == 401


def test_a_path_outside_the_hub_api_gets_no_ticket(client):
    for body in ({"paths": ["/etc/passwd"]}, {"paths": [_GET_PATH, "/etc/passwd"]}, {"paths": []}, {}):
        assert client.post("/admin/api/auth/ticket", json=body, headers=_BEARER).status_code == 400, body
    too_many = {"paths": [f"/admin/api/hub/status?n={i}" for i in range(5)]}
    assert client.post("/admin/api/auth/ticket", json=too_many, headers=_BEARER).status_code == 400


def test_one_request_mints_a_ticket_per_path(client):
    paths = ["/admin/api/hub/requests/stream", "/admin/api/hub/log/tail"]
    res = client.post("/admin/api/auth/ticket", json={"paths": paths}, headers=_BEARER)
    tickets = res.json()["tickets"]
    assert sorted(tickets) == sorted(paths)
    assert len(set(tickets.values())) == 2
    # each ticket opens its own path only
    assert client.get(f"{paths[0]}?ticket={tickets[paths[1]]}", headers=_REMOTE).status_code == 401


def test_the_bearer_in_the_query_string_is_not_read(client):
    assert client.get(f"{_GET_PATH}?token={_TOKEN}", headers=_REMOTE).status_code == 401


def test_a_ticket_admits_one_get_on_its_own_path(client):
    ticket = _mint(client, _GET_PATH)
    assert client.get(f"{_GET_PATH}?ticket={ticket}", headers=_REMOTE).status_code == 200
    assert client.get(f"{_GET_PATH}?ticket={ticket}", headers=_REMOTE).status_code == 401


def test_a_ticket_offered_on_another_path_is_refused_and_spent(client):
    ticket = _mint(client, _GET_PATH)
    assert client.get(f"/admin/api/hub/counters?ticket={ticket}", headers=_REMOTE).status_code == 401
    assert client.get(f"{_GET_PATH}?ticket={ticket}", headers=_REMOTE).status_code == 401


def test_a_ticket_never_authorises_a_write(client):
    ticket = _mint(client, "/admin/api/restart")
    res = client.post(f"/admin/api/restart?ticket={ticket}", json={"target": "app"}, headers=_REMOTE)
    assert res.status_code == 401


def _ws_admitted(client: TestClient, ticket: str) -> bool:
    try:
        with client.websocket_connect(f"{_WS_PATH}?ticket={ticket}", headers=_REMOTE) as ws:
            return ws.receive_json()["type"] == "error"  # the stubbed upstream's frame
    except WebSocketDisconnect as exc:
        assert exc.code == 1008
        return False


def test_a_socket_ticket_opens_one_connection(client):
    assert_ticket_single_use(
        mint=lambda: _mint(client, _WS_PATH),
        redeem=lambda ticket: _ws_admitted(client, ticket),
    )


def test_the_bearer_in_a_socket_url_is_not_read(client):
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(f"{_WS_PATH}?token={_TOKEN}", headers=_REMOTE):
            pass
    assert excinfo.value.code == 1008


def test_an_expired_ticket_is_refused():
    now = [0.0]
    store = TicketStore(clock=lambda: now[0])
    ticket = store.mint("/admin/api/x")
    now[0] = TICKET_TTL_SECONDS + 1
    assert store.redeem(ticket, "/admin/api/x") is False


def test_the_store_is_bounded():
    store = TicketStore()
    first = store.mint("/admin/api/x")
    for _ in range(1000):
        store.mint("/admin/api/x")
    assert store.redeem(first, "/admin/api/x") is False
