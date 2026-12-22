"""Every backend the hub spawns listens on loopback only.

llama-server, whisper-server and the tts/parakeet shims have no auth of their
own; the hub reaches them on 127.0.0.1 and peer hosts go through the owning
hub's authenticated port, so none of them may bind every interface.
"""

from __future__ import annotations

import sys

import pytest

from src import host_profile
from src.model_registry import Model
from src.process import backend_process as bp


def _stub_install(tmp_path, monkeypatch, binary_attr: str) -> Model:
    weights = tmp_path / "weights.bin"
    weights.touch()
    binary = tmp_path / "server.exe"
    binary.touch()
    monkeypatch.setattr(bp, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(bp, binary_attr, lambda: binary)
    return weights


def _host_of(cmd: list[str]) -> str:
    return cmd[cmd.index("--host") + 1]


def test_llama_server_binds_loopback_only(tmp_path, monkeypatch):
    _stub_install(tmp_path, monkeypatch, "llama_server_binary")
    model = Model(id="t", display_name="t", backend="openai", engine="llama-server",
                  port=18001, model_path="weights.bin")
    cmd = bp.build_command(model)
    assert _host_of(cmd) == "127.0.0.1"
    assert "0.0.0.0" not in cmd


def test_whisper_server_binds_loopback_only(tmp_path, monkeypatch):
    _stub_install(tmp_path, monkeypatch, "whisper_server_binary")
    model = Model(id="t", display_name="t", backend="whisper", engine="whisper-server",
                  port=18002, model_path="weights.bin")
    cmd = bp.build_command(model)
    assert _host_of(cmd) == "127.0.0.1"
    assert "0.0.0.0" not in cmd


@pytest.mark.parametrize("module_name", ["src.tts_server", "src.parakeet_server"])
def test_shim_servers_bind_loopback_only(module_name, monkeypatch):
    __import__(module_name)
    mod = sys.modules[module_name]
    seen: dict = {}
    monkeypatch.setattr(mod, "resolve_model_for_engine",
                        lambda model_id, engine: Model(id=model_id, display_name=model_id,
                                                       backend="tts", port=18003))
    monkeypatch.setattr(mod, "build_app", lambda *a, **kw: object())
    monkeypatch.setattr(mod.uvicorn, "run", lambda app, **kw: seen.update(kw))
    assert mod.main([]) == 0
    assert seen["host"] == "127.0.0.1"


def test_hub_bind_host_defaults_to_loopback_without_config_key(monkeypatch):
    monkeypatch.setattr(host_profile, "_load_config", lambda: {"hub": {"port": 8000}})
    assert host_profile.hub_bind_host() == "127.0.0.1"


def test_hub_bind_host_honours_the_configured_address(monkeypatch):
    monkeypatch.setattr(host_profile, "_load_config", lambda: {"hub": {"bind_host": "0.0.0.0"}})
    assert host_profile.hub_bind_host() == "0.0.0.0"
