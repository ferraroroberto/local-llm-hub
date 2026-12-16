"""A linked git worktree reads the primary checkout's machine overlay.

``git worktree add`` checks out tracked files only, so a worktree has no
``config/machines.local.yaml``. Without a fallback, anything measured there
covers this machine alone and nothing says so. The fallback must not hand a
branch checkout control of the peers, and must never write into the primary.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from src import config_write, host_profile, model_registry
from src.fleet import fleet_reconcile

CONFIG = {
    "hub": {"config_write_host": "alpha"},
    "hosts": {
        "alpha": {"platform": "linux", "enabled": []},
        "beta": {"platform": "linux", "enabled": []},
    },
    "models": {},
}
OVERLAY = {"hosts": {"beta": {"address": "192.0.2.20"}}}


def _git(repo: Path, *args: str) -> None:
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.com",
         "-c", "core.hooksPath=no-hooks", *args],
        capture_output=True, text=True, check=True, creationflags=flags,
    )


def _use(monkeypatch, checkout: Path) -> None:
    monkeypatch.setattr(host_profile, "CONFIG_PATH", checkout / "config" / "models.yaml")
    monkeypatch.setattr(model_registry, "CONFIG_PATH", host_profile.CONFIG_PATH, raising=False)
    host_profile._CONFIG_CACHE.clear()


@pytest.fixture
def checkouts(tmp_path, monkeypatch):
    """(primary, worktree): a real repo with a gitignored overlay only in the
    primary, and the config in use pointed at the worktree."""
    primary = tmp_path / "primary"
    (primary / "config").mkdir(parents=True)
    _git(primary, "init", "--initial-branch=main")
    (primary / "config" / "models.yaml").write_text(yaml.safe_dump(CONFIG), encoding="utf-8")
    (primary / ".gitignore").write_text("config/machines.local.yaml\n", encoding="utf-8")
    _git(primary, "add", ".")
    _git(primary, "commit", "-m", "init")
    (primary / "config" / "machines.local.yaml").write_text(
        yaml.safe_dump(OVERLAY), encoding="utf-8"
    )
    worktree = tmp_path / "primary-wt-1"
    _git(primary, "worktree", "add", str(worktree), "-b", "feature")
    monkeypatch.setenv("LOCAL_LLM_HUB_HOST", "alpha")
    _use(monkeypatch, worktree)
    yield primary, worktree
    host_profile._CONFIG_CACHE.clear()


def test_worktree_reads_the_primary_overlay(checkouts):
    primary, worktree = checkouts
    assert not (worktree / "config" / "machines.local.yaml").exists()
    assert host_profile.primary_checkout() == primary.resolve()
    assert host_profile.get_host("beta").address == "192.0.2.20"


def test_the_primary_is_not_a_worktree(checkouts, monkeypatch):
    primary, _ = checkouts
    _use(monkeypatch, primary)
    assert host_profile.primary_checkout() is None


def test_a_worktrees_own_overlay_wins(checkouts):
    _, worktree = checkouts
    (worktree / "config" / "machines.local.yaml").write_text(
        yaml.safe_dump({"hosts": {"beta": {"address": "192.0.2.99"}}}), encoding="utf-8"
    )
    assert host_profile.get_host("beta").address == "192.0.2.99"


def test_missing_overlay_is_warned(checkouts, caplog):
    primary, _ = checkouts
    (primary / "config" / "machines.local.yaml").unlink()
    with caplog.at_level("WARNING", logger="src.host_profile"):
        assert host_profile.get_host("beta").address is None
    assert "machines.local.yaml is missing" in caplog.text


def test_single_machine_config_has_no_peers_to_warn_about(write_config, caplog):
    write_config({"hosts": {"alpha": {"platform": "linux", "enabled": []}}, "models": {}})
    with caplog.at_level("WARNING", logger="src.host_profile"):
        host_profile.all_hosts()
    assert "machines.local.yaml" not in caplog.text


def test_dormant_toggle_in_a_worktree_leaves_the_primary_alone(checkouts):
    primary, worktree = checkouts
    source = primary / "config" / "machines.local.yaml"
    before = source.read_bytes()

    assert config_write.set_host_dormant("beta", True) is True

    assert source.read_bytes() == before
    local = worktree / "config" / "machines.local.yaml"
    assert yaml.safe_load(local.read_text(encoding="utf-8"))["hosts"]["beta"] == {
        "address": "192.0.2.20", "dormant": True,
    }


def test_reconcile_from_a_worktree_never_touches_a_peer(checkouts, monkeypatch):
    seen: list = []

    async def fake_reconcile_host(host_id, desired, active_id):
        seen.append(host_id)
        return {"ok": True}

    monkeypatch.setattr(fleet_reconcile, "_reconcile_host", fake_reconcile_host)
    monkeypatch.setattr(
        model_registry, "desired_placement", lambda: {"alpha": ["m1"], "beta": ["m1"]}
    )

    results = asyncio.run(fleet_reconcile.reconcile_once())

    assert seen == ["alpha"]
    assert results["beta"] == {"worktree": True, "reachable": None}


def test_config_drift_sync_stands_down_in_a_worktree(checkouts, monkeypatch):
    async def never(_seconds):
        raise AssertionError("the drift loop went on to poll peers")

    monkeypatch.setattr(config_write.asyncio, "sleep", never)
    assert config_write.is_write_host()
    asyncio.run(config_write.config_drift_sync_loop())
