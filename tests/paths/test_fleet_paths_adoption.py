"""The vendored fleet_paths resolver and the one setting that takes a ``~`` path."""

from __future__ import annotations

from pathlib import Path

from src import fleet_paths
from src.fleet import remote_bootstrap


def test_fleet_root_env_wins_over_the_marker_walk(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEET_ROOT", str(tmp_path))
    resolved = fleet_paths.fleet_root()
    assert resolved.path == tmp_path
    assert resolved.source == "env:FLEET_ROOT"


def test_repo_is_unknown_when_its_folder_is_absent(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEET_ROOT", str(tmp_path))
    resolved = fleet_paths.repo("no-such-repo")
    assert resolved.path is None
    assert "no-such-repo" in resolved.reason


def test_ssh_key_path_expands_a_leading_tilde(monkeypatch, synthetic_host):
    monkeypatch.setenv("LOCAL_LLM_HUB_SSH_KEY", "~/.ssh/hub-key")
    assert Path(remote_bootstrap._ssh_key_path()) == synthetic_host.home / ".ssh" / "hub-key"


def test_ssh_key_path_unset_stays_none(monkeypatch):
    monkeypatch.delenv("LOCAL_LLM_HUB_SSH_KEY", raising=False)
    assert remote_bootstrap._ssh_key_path() is None
