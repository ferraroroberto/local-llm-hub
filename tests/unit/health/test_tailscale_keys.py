"""Tailscale key watch: the four states, a failed read, and one alert per key and state.

The status document is synthetic (example names, fixed clock), and the reader and
the sender are fakes, so no test touches a tailnet or Telegram.
"""

from __future__ import annotations

import copy
import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from src import server as server_mod
from src.health import settings
from src.health.probes import tailscale_keys
from src.health.resources.resource_store import ResourceStore

# conftest replaces the module attribute; the reader's own tests need the real one.
REAL_READ_STATUS = tailscale_keys.read_status
NOW_DT = datetime(2030, 1, 1, tzinfo=timezone.utc)
NOW = NOW_DT.timestamp()


def _node(name: str, days=None, **over):
    node = {"ID": f"id-{name}", "HostName": name, "DNSName": f"{name}.example-tailnet.ts.net."}
    if days is not None:
        node["KeyExpiry"] = (NOW_DT + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {**node, **over}


def _status(*peers, **over) -> str:
    return json.dumps({"BackendState": "Running", "Self": _node("self-node", 200),
                       "Peer": {f"key{i}": p for i, p in enumerate(peers)}, **over})


def _cfg(telegram: bool = True):
    cfg = copy.deepcopy(settings.DEFAULTS)
    cfg["tailscale_keys"]["alert"]["enabled"] = telegram
    return cfg


class Rig:
    """A watch over a changeable status read, with every delivery recorded."""

    def __init__(self, path, write_host: bool = True):
        self.raw, self.error, self.sent, self.delivers = _status(), None, [], True
        self._path, self._write_host = path, write_host
        self.restart()

    def restart(self) -> None:
        self.watch = tailscale_keys.TailscaleKeyWatch(
            read=lambda: (None, self.error) if self.error else (self.raw, None),
            store=ResourceStore(self._path), send=self._send, raises_alerts=lambda: self._write_host)

    def _send(self, text, _cfg):
        self.sent.append(text)
        return (True, None) if self.delivers else (False, "no route")

    def peers(self, block):
        return {p["name"]: p for p in block["peers"]}


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path / "alerts.sqlite3")


def test_each_state_and_its_days_left(rig):
    rig.raw = _status(_node("fine", 14.5), _node("soon", 14), _node("gone", -3, Expired=True),
                      _node("past-date", -0.5), _node("no-expiry"),
                      _node("garbled", KeyExpiry="next spring"))
    block = rig.watch.tick(_cfg(), now=NOW)
    peers = rig.peers(block)
    assert {n: (p["state"], p["days_left"]) for n, p in peers.items()} == {
        "self-node": ("ok", 200.0), "fine": ("ok", 14.5), "soon": ("warning", 14.0),
        "gone": ("critical", -3.0), "past-date": ("critical", -0.5),
        "no-expiry": ("ok", None), "garbled": ("unknown", None)}
    assert block["state"] == "critical"
    assert "tailscale up" in peers["gone"]["fix"] and "admin console" in peers["soon"]["fix"]


@pytest.mark.parametrize("raw,error", [
    (None, "the tailscale command was not found"),
    ("not json", None),
    ("[]", None),
    (_status(BackendState="Stopped"), None),
    (_status(Self=None), None),
])
def test_a_failed_read_turns_every_known_node_unknown(rig, raw, error):
    assert rig.watch.block(NOW)["state"] == "unknown"
    rig.raw = _status(_node("fine", 90))
    assert rig.watch.tick(_cfg(), now=NOW)["state"] == "ok"
    rig.raw, rig.error = raw, error
    block = rig.watch.tick(_cfg(), now=NOW + 900)
    assert block["state"] == "unknown" and block["reason"]
    assert {(p["name"], p["state"], p["days_left"]) for p in block["peers"]} == {
        ("self-node", "unknown", None), ("fine", "unknown", None)}
    assert rig.sent == []


def test_a_stale_read_is_unknown(rig):
    rig.watch.tick(_cfg(), now=NOW)
    assert rig.watch.block(NOW + 900)["state"] == "ok"
    assert rig.watch.block(NOW + 4 * 900)["state"] == "unknown"


def test_one_warning_then_one_expiry_alert_and_none_repeats(rig):
    rig.raw = _status(_node("soon", 10))
    for i in range(3):
        rig.watch.tick(_cfg(), now=NOW + i * 900)
    rig.restart()
    rig.watch.tick(_cfg(), now=NOW + 3600)
    assert len(rig.sent) == 1 and "expires in" in rig.sent[0]
    # A failed read in between is not a state change.
    rig.error = "down"
    rig.watch.tick(_cfg(), now=NOW + 7200)
    rig.error = None
    for i in range(3):
        rig.watch.tick(_cfg(), now=NOW + 11 * 86400 + i * 900)
    assert len(rig.sent) == 2 and "has expired" in rig.sent[1]
    assert "tailscale up" in rig.sent[1] and "admin console" in rig.sent[1]
    # A renewed key that later runs low is a new alert.
    rig.raw = _status(_node("soon", 190))
    rig.watch.tick(_cfg(), now=NOW + 12 * 86400)
    rig.watch.tick(_cfg(), now=NOW + 180 * 86400)
    assert len(rig.sent) == 3


def test_each_key_alerts_on_its_own(rig):
    rig.raw = _status(_node("a", -1), _node("b", -1), _node("c", 5))
    rig.watch.tick(_cfg(), now=NOW)
    rig.watch.tick(_cfg(), now=NOW + 900)
    assert len(rig.sent) == 3


def test_a_failed_delivery_is_retried_until_it_lands(rig):
    rig.raw, rig.delivers = _status(_node("gone", -1)), False
    rig.watch.tick(_cfg(), now=NOW)
    rig.delivers = True
    rig.watch.tick(_cfg(), now=NOW + 900)
    block = rig.watch.tick(_cfg(), now=NOW + 1800)
    assert len(rig.sent) == 2
    assert [a["delivery"] for a in block["alerts"]] == ["failed", "sent"]


def test_delivery_off_raises_once_and_switching_it_on_sends_the_open_alert(rig):
    rig.raw = _status(_node("gone", -1))
    rig.watch.tick(_cfg(telegram=False), now=NOW)
    block = rig.watch.tick(_cfg(telegram=False), now=NOW + 900)
    assert rig.sent == [] and [a["delivery"] for a in block["alerts"]] == ["off"]
    rig.watch.tick(_cfg(), now=NOW + 1800)
    rig.watch.tick(_cfg(), now=NOW + 2700)
    assert len(rig.sent) == 1


def test_only_the_write_host_raises(tmp_path):
    rig = Rig(tmp_path / "alerts.sqlite3", write_host=False)
    rig.raw = _status(_node("gone", -1))
    block = rig.watch.tick(_cfg(), now=NOW)
    assert block["state"] == "critical" and block["alerts"] == [] and rig.sent == []


def test_the_endpoint_serves_the_block_and_leaves_the_verdict_alone(monkeypatch, rig, config_with_example_identity):
    rig.raw = _status(_node("workstation", 90), _node("gone", -1))
    monkeypatch.setattr(tailscale_keys, "WATCH", rig.watch)
    client = TestClient(server_mod.app)
    before = client.get("/admin/api/machines/health").json()
    assert before["tailscale_keys"]["state"] == "unknown"
    rig.watch.tick(_cfg())
    body = client.get("/admin/api/machines/health").json()
    assert len(body["tailscale_keys"]["peers"]) == 3
    assert body["verdict"] == before["verdict"] and body["findings"] == before["findings"]


def test_the_read_only_runs_status_and_names_each_failure(monkeypatch):
    calls = []

    def _run(args, **kwargs):
        calls.append(args[1:])
        return subprocess.CompletedProcess(args, 0, "{}", "")

    monkeypatch.setattr(tailscale_keys.shutil, "which", lambda name: "tailscale-stub")
    monkeypatch.setattr(tailscale_keys.subprocess, "run", _run)
    assert REAL_READ_STATUS() == ("{}", None)
    assert calls == [["status", "--json"]]

    def _slow(args, **kwargs):
        raise subprocess.TimeoutExpired(args, 15)

    monkeypatch.setattr(tailscale_keys.subprocess, "run", _slow)
    assert "did not answer" in REAL_READ_STATUS()[1]
    monkeypatch.setattr(tailscale_keys.subprocess, "run",
                        lambda args, **k: subprocess.CompletedProcess(args, 1, "", "x"))
    assert "exited 1" in REAL_READ_STATUS()[1]
    monkeypatch.setattr(tailscale_keys.shutil, "which", lambda name: None)
    assert "not found" in REAL_READ_STATUS()[1]
