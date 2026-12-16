"""Dead temp-folder entries leave the Gemini project list before AgentsView reads it."""

from __future__ import annotations

import asyncio
import json

import pytest

from src.usage import agentsview_service, gemini_project_prune


@pytest.fixture
def gemini(tmp_path, monkeypatch):
    temp = tmp_path / "temp"
    (temp / "alive").mkdir(parents=True)
    root = tmp_path / "gemini"
    root.mkdir()
    monkeypatch.setenv("GEMINI_DIR", str(root))
    monkeypatch.setattr(gemini_project_prune.tempfile, "gettempdir", lambda: str(temp))
    projects = {
        str(temp / "gone"): "gone",
        str(temp / "alive"): "alive",
        str(tmp_path / "moved-checkout"): "checkout",
    }
    target = root / "projects.json"
    target.write_text(json.dumps({"projects": projects, "other": 1}), encoding="utf-8")
    return target, str(temp / "gone")


def test_only_vanished_temp_folders_are_removed(gemini):
    target, gone = gemini
    before = json.loads(target.read_text(encoding="utf-8"))

    assert gemini_project_prune.prune_dead_temp_projects() == [gone]

    del before["projects"][gone]
    assert json.loads(target.read_text(encoding="utf-8")) == before


def test_malformed_list_is_left_alone(gemini):
    target, _ = gemini
    target.write_text("{not json", encoding="utf-8")

    assert gemini_project_prune.prune_dead_temp_projects() == []
    assert target.read_text(encoding="utf-8") == "{not json"


def test_launch_prunes_even_when_already_serving(gemini, monkeypatch):
    target, gone = gemini

    async def _serving():
        return {"reachable": True, "host": "http://127.0.0.1:1"}

    monkeypatch.setattr(agentsview_service, "agentsview_health", _serving)
    monkeypatch.setattr("src.process.server_process.find_port_pids", lambda port: [])
    monkeypatch.setattr(
        agentsview_service, "_spawn_agentsview",
        lambda exe: pytest.fail("a second instance was started"),
    )

    result = asyncio.run(agentsview_service.launch_agentsview())

    assert result["steps"][0]["detail"] == "already serving"
    assert gone not in json.loads(target.read_text(encoding="utf-8"))["projects"]
