"""The hub never serves the network without a bearer token.

``src.server.main()`` is the one launch path (tray, ``run_hub``, systemd,
LaunchAgent). A non-loopback ``hub.bind_host`` with no ``auth_token`` binds
loopback only and logs a ❌; a configured token or a loopback bind passes
through unchanged. Pinned with ``uvicorn.run`` stubbed and a synthetic config.
"""

from __future__ import annotations

import os

os.environ.setdefault("LOCAL_LLM_HUB_HOST", "tower")

import logging
from typing import Any

import pytest
import uvicorn

from src import server as server_mod
from src import webapp_config as webapp_config_mod
from src.webapp_config import WebappConfig, WebappConfigError


def _run_main(monkeypatch: pytest.MonkeyPatch, bind_host: str, load: Any) -> str:
    captured: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: captured.update(kw))
    monkeypatch.setattr(server_mod, "hub_bind_host", lambda: bind_host)
    monkeypatch.setattr(webapp_config_mod, "load_webapp_config", load)
    server_mod.main()
    return captured["host"]


def test_wide_bind_without_token_falls_back_to_loopback(monkeypatch, caplog):
    with caplog.at_level(logging.ERROR, logger="src.webapp_config"):
        host = _run_main(monkeypatch, "0.0.0.0", lambda: WebappConfig(auth_token=""))
    assert host == "127.0.0.1"
    assert any("no auth_token" in r.getMessage() for r in caplog.records)


def test_wide_bind_with_unreadable_config_falls_back_to_loopback(monkeypatch, caplog):
    def _broken() -> WebappConfig:
        raise WebappConfigError("synthetic parse failure")

    with caplog.at_level(logging.ERROR, logger="src.webapp_config"):
        host = _run_main(monkeypatch, "0.0.0.0", _broken)
    assert host == "127.0.0.1"
    assert any("could not be loaded" in r.getMessage() for r in caplog.records)


def test_wide_bind_with_token_is_unchanged(monkeypatch):
    host = _run_main(monkeypatch, "0.0.0.0", lambda: WebappConfig(auth_token="synthetic"))
    assert host == "0.0.0.0"


@pytest.mark.parametrize("loopback", ["127.0.0.1", "localhost", "::1", "127.0.0.2"])
def test_loopback_bind_needs_no_token(monkeypatch, loopback):
    def _unused() -> WebappConfig:
        raise AssertionError("a loopback bind must not read the token")

    assert _run_main(monkeypatch, loopback, _unused) == loopback
