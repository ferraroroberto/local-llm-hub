"""Who may reach the machine actions: this machine, the tailnet, the token, and nobody else."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app_web import server as admin_server
from src.health.actions import runner
from src.health.actions.errors import ActionRefused
from src.webapp_config import WebappConfig

DRY_RUN, RUN = "/api/machines/actions/dry-run", "/api/machines/actions/run"
HOST = "hub.tail-example.ts.net"
SERVE = {"X-Forwarded-For": "100.101.102.103", "X-Forwarded-Proto": "https", "X-Forwarded-Host": HOST, "Host": HOST}
PUBLIC = "203.0.113.5"


class FakeRunner:
    def __init__(self):
        self.callers = []

    async def dry_run(self, name, target):
        if name == "refuse":
            raise ActionRefused("hub", "Refused: it belongs to this hub")
        return {"confirm": "c"}

    async def run(self, name, target, confirm, caller):
        self.callers.append(caller)
        return {"ok": True}

    async def log(self):
        return {"entries": []}


@pytest.fixture
def fake(monkeypatch):
    fake = FakeRunner()
    monkeypatch.setattr(runner, "RUNNER", fake)
    return fake


def _status(headers, *, token="secret123", client="127.0.0.1", base="http://127.0.0.1:8000", allow=()):
    app = admin_server.create_app()
    app.state.webapp_config = WebappConfig(auth_token=token, extra_allowlist=list(allow))
    http = TestClient(app, base_url=base, client=(client, 50000))
    statuses = {http.post(path, json={"action": "a", "confirm": "c"}, headers=headers).status_code for path in (DRY_RUN, RUN)}
    assert len(statuses) == 1
    return statuses.pop()


def test_this_machine_the_tailnet_and_the_token_are_admitted_and_named(fake):
    assert _status({}) == 200
    assert _status(SERVE) == 200
    assert _status({**SERVE, "Origin": f"https://{HOST}", "Sec-Fetch-Site": "same-origin"}) == 200
    assert _status({}, client="100.101.102.103", base="http://100.64.0.9:8000") == 200
    assert _status({"Authorization": "Bearer secret123"}, client=PUBLIC) == 200
    assert fake.callers == ["this machine", "tailnet 100.101.102.103", "tailnet 100.101.102.103",
                            "tailnet 100.101.102.103", "token"]


@pytest.mark.parametrize("headers", [
    {"CF-Ray": "1", "CF-Connecting-IP": PUBLIC, "X-Forwarded-For": PUBLIC},
    {**SERVE, "CF-Ray": "1", "CF-Connecting-IP": PUBLIC},  # a forged tailnet address through cloudflared
    {**SERVE, "Tailscale-Funnel-Request": "?1"},
    {**SERVE, "X-Forwarded-For": PUBLIC},
    {**SERVE, "X-Forwarded-For": f"100.101.102.103, {PUBLIC}"},  # a proxy that appended the real caller
    {"X-Forwarded-Proto": "https"},
    {**SERVE, "Origin": "https://example.com"},
    {**SERVE, "Origin": "https://other.tail-elsewhere.ts.net"},
    {**SERVE, "Sec-Fetch-Site": "cross-site"},
    {**SERVE, "X-Forwarded-Host": "rebound.example.com", "Origin": "https://rebound.example.com"},
    {"Origin": "https://example.com"},
])
@pytest.mark.parametrize("token", ["secret123", ""])
def test_a_public_tunnel_or_a_page_off_the_tailnet_is_refused_even_with_no_token_set(fake, headers, token):
    assert _status(headers, token=token) == 401
    assert fake.callers == []


def test_a_remote_address_is_refused_even_when_allowlisted_and_so_is_a_tailnet_block_on_another_network(fake):
    assert _status({}, client=PUBLIC, allow=[PUBLIC]) == 401
    assert _status({}, client="100.101.102.103", base="http://192.0.2.10:8000") == 401
    assert _status({"Authorization": "Bearer nope"}, client=PUBLIC) == 401


def test_a_refusal_carries_its_class_and_reason(fake):
    http = TestClient(admin_server.create_app())
    answer = http.post(DRY_RUN, json={"action": "refuse"})
    assert answer.status_code == 409
    assert answer.json()["detail"] == {"refused": "hub", "reason": "Refused: it belongs to this hub"}
    assert http.get("/api/machines/actions").json()["entries"] == []


def test_the_real_actions_reject_an_unknown_name_and_a_bad_target():
    http = TestClient(admin_server.create_app())
    assert http.post(DRY_RUN, json={"action": "reboot"}).status_code == 404
    assert http.post(DRY_RUN, json={"action": "stop-process", "target": {"pid": "4"}}).status_code == 422
