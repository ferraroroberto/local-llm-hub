"""The log and temp cleanup report: fleet folders only, honest unknowns, and nothing removed."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from src.health import hygiene

NOW = 2_000_000_000.0
MB = 1024 * 1024


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    root = tmp_path / "fleet"
    (root / "repo" / "logs").mkdir(parents=True)
    monkeypatch.setenv("FLEET_ROOT", str(root))
    return root


def _write(path: Path, mb: float, age_days: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * int(mb * MB))
    os.utime(path, (NOW - age_days * 86400, NOW - age_days * 86400))


def _link(link: Path, target: Path) -> None:
    """A junction on Windows (no privilege needed), a symlink elsewhere."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def _report(tmp_path: Path, *tasks: dict) -> dict:
    config = tmp_path / "hygiene.json"
    config.write_text(json.dumps({"tasks": list(tasks)}), encoding="utf-8")
    return hygiene.report(config, now=NOW)


def _task(folder: str, task_id: str = "t", **bounds) -> dict:
    return {"id": task_id, "folder": folder, **(bounds or {"max_age_days": 30})}


def _tree(root: Path) -> list:
    return sorted((str(p), p.stat().st_size, p.stat().st_mtime) for p in root.rglob("*"))


def test_files_past_each_bound_are_counted_and_nothing_is_removed(fleet, tmp_path):
    logs = fleet / "repo" / "logs"
    _write(logs / "new.log", 1, 1)
    _write(logs / "mid.log", 2, 10)
    _write(logs / "sub" / "old.log", 3, 40)
    before = _tree(fleet)

    body = _report(tmp_path, _task("repo/logs", "age"), _task("repo/logs", "size", max_total_mb=2))

    age, size = body["tasks"]
    assert body["state"] == "ok"
    assert (age["files"], age["bytes"]) == (1, 3 * MB)
    assert (size["files"], size["bytes"]) == (2, 5 * MB)
    assert age["line"] == "age: 1 files, 3.0 MB past 30 days"
    assert _tree(fleet) == before


@pytest.mark.parametrize("folder", [
    "../outside/logs", "repo/../../outside", "repo", "/var/log", "C:/Windows/Temp", "//server/share/logs",
])
def test_a_folder_outside_the_fleet_is_rejected_at_load(fleet, tmp_path, folder):
    [task] = hygiene.load_tasks(_config(tmp_path, _task(folder)))
    assert task.rejected and task.path is None


def _config(tmp_path: Path, task: dict) -> Path:
    config = tmp_path / "hygiene.json"
    config.write_text(json.dumps({"tasks": [task]}), encoding="utf-8")
    return config


@pytest.mark.parametrize("folder", ["repo/escape", "repo/escape/deeper", "repo/escape/missing", "repo/to-repo"])
def test_a_link_that_leads_outside_is_rejected(fleet, tmp_path, folder):
    outside = tmp_path / "outside"
    _write(outside / "deeper" / "keep.log", 1, 90)
    _link(fleet / "repo" / "escape", outside)
    _link(fleet / "repo" / "to-repo", fleet / "repo")

    [task] = hygiene.load_tasks(_config(tmp_path, _task(folder)))

    assert task.rejected and task.path is None


def test_a_link_inside_a_task_folder_is_not_followed(fleet, tmp_path):
    outside = tmp_path / "outside"
    _write(outside / "old.log", 1, 90)
    _link(fleet / "repo" / "logs" / "escape", outside)

    [row] = _report(tmp_path, _task("repo/logs"))["tasks"]

    assert (row["state"], row["files"]) == ("ok", 0)


@pytest.mark.parametrize("task", [
    {"id": "t", "folder": "repo/logs"},
    {"id": "t", "folder": "repo/logs", "max_age_days": 0},
    {"id": "t", "folder": "repo/logs", "max_age_day": 3},
    {"folder": "repo/logs", "max_age_days": 3},
])
def test_an_incomplete_task_is_rejected(fleet, tmp_path, task):
    [row] = _report(tmp_path, task)["tasks"]
    assert row["state"] == "rejected" and row["bytes"] is None


def _refuse(_path):
    raise PermissionError(13, "Access is denied")


@pytest.mark.parametrize("folder, refused", [("repo/missing", False), ("repo/logs", True)])
def test_a_folder_that_cannot_be_read_is_unknown_never_zero(fleet, tmp_path, monkeypatch, folder, refused):
    if refused:
        monkeypatch.setattr(hygiene.os, "scandir", _refuse)

    body = _report(tmp_path, _task(folder))
    [row] = body["tasks"]

    assert body["state"] == row["state"] == "unknown"
    assert row["files"] is None and row["bytes"] is None
    assert str(fleet) not in row["line"]


def test_an_unknown_fleet_root_or_config_is_unknown(fleet, tmp_path, monkeypatch):
    assert hygiene.report(tmp_path / "absent.json")["tasks"] is None
    monkeypatch.setenv("FLEET_ROOT", str(tmp_path / "nowhere"))
    [row] = _report(tmp_path, _task("repo/logs"))["tasks"]
    assert row["state"] == "unknown" and row["bytes"] is None
