"""The protection list: every protected class is refused with its reason, on invented processes."""

from __future__ import annotations

import pytest

from src.diagnostics import attribution
from src.health.actions import protection as p

TARGET = 500
ROOT = "/fleet"


@pytest.fixture(autouse=True)
def _fleet_folder(monkeypatch):
    monkeypatch.setattr(attribution, "load_rules", lambda platform=None: {
        "fleet_roots": [ROOT + "/"], "binaries": {}, "cmdline_contains": {}, "path_prefixes": []})


def _row(pid, name, *args, ppid=10, exe=None, started=100.0):
    exe = exe or f"/apps/{name}"
    return {"pid": pid, "ppid": ppid, "name": name, "started_at": started, "exe": exe, "args": [exe, *args]}


SHELL = _row(10, "explorer.exe", ppid=0, started=1.0, exe="C:\\Windows\\explorer.exe")
EDITOR = _row(TARGET, "editor.exe")


def _refusal(target, *others, **reading):
    facts = {"cwd": "/home/me", "env": ["PATH"], "listening": {}, "model_ports": {8081}, "hub_pid": 9999,
             "fleet_known": True, "system_root": "C:\\Windows", **reading}
    return p.refusal(target["pid"], target["started_at"], p.Reading(rows=[SHELL, target, *others], **facts))


def test_an_ordinary_program_and_a_readable_orphan_may_be_stopped():
    assert _refusal(EDITOR) is None
    assert _refusal({**EDITOR, "ppid": 77}) is None


@pytest.mark.parametrize("target, kind", [
    (_row(TARGET, "python.exe", "-m", "src.host", exe=f"{ROOT}/app-launcher/.venv/python.exe"), p.LAUNCHER),
    (_row(TARGET, "python.exe", "-m", "src.host", exe=f"{ROOT}/app-launcher-lite/.venv/python.exe"), p.LAUNCHER),
    (_row(TARGET, "python.exe", "-m", "src.server", exe=f"{ROOT}/local-llm-hub/.venv/python.exe"), p.HUB),
    (_row(TARGET, "python.exe", "-m", "src.server", exe=f"{ROOT}/local-llm-hub-lite/.venv/python.exe"), p.HUB),
    (_row(TARGET, "llama-server.exe"), p.HUB),
    (_row(TARGET, "whisper-server.exe"), p.HUB),
    (_row(TARGET, "claude.exe"), p.SESSION),
    (_row(TARGET, "node.exe", "/npm/@openai/codex/bin/codex.js"), p.SESSION),
    (_row(TARGET, "claude.exe", "--channels", "plugin:chat"), p.MESSAGING),
    (_row(TARGET, "tailscaled.exe"), p.REMOTE_ACCESS),
    (_row(TARGET, "cloudflared.exe"), p.REMOTE_ACCESS),
    (_row(TARGET, "sshd.exe"), p.REMOTE_ACCESS),
    (_row(TARGET, "sshd-session.exe"), p.REMOTE_ACCESS),
    (_row(TARGET, "ssh.exe"), p.REMOTE_ACCESS),
    (_row(TARGET, "lsass.exe"), p.WINDOWS),
    (_row(TARGET, "conhost.exe", exe="C:\\Windows\\System32\\conhost.exe"), p.WINDOWS),
    (_row(TARGET, "vmmemWSL"), p.DOCKER_WSL),
    (_row(TARGET, "wsl.exe", exe="C:\\Windows\\System32\\wsl.exe"), p.DOCKER_WSL),
    (_row(TARGET, "com.docker.backend.exe"), p.DOCKER_WSL),
    (_row(TARGET, "python.exe", "-m", "app", exe=f"{ROOT}/photo-tool/.venv/python.exe"), p.FLEET_APP),
])
def test_each_protected_class_is_refused_with_its_reason(target, kind):
    refused = _refusal(target)
    assert refused.kind == kind and p.REASONS[kind] in refused.reason


def test_the_hub_itself_and_whatever_listens_on_a_model_port_are_the_hubs():
    assert _refusal(EDITOR, hub_pid=TARGET).kind == p.HUB
    assert _refusal(EDITOR, listening={TARGET: [8081]}).kind == p.HUB
    assert _refusal(EDITOR, listening={TARGET: [9]}) is None


def test_everything_above_beside_and_below_a_session_is_refused():
    terminal = _row(TARGET, "terminal.exe")
    session = _row(600, "claude.exe", ppid=TARGET, started=200.0)
    assert _refusal(terminal, session).kind == p.SESSION
    beside = _row(700, "console.exe", ppid=TARGET, started=150.0)
    assert _refusal(beside, terminal, session).kind == p.SESSION
    below = _row(800, "tool.exe", ppid=600, started=300.0)
    assert _refusal(below, terminal, session).kind == p.SESSION
    channel = _row(600, "claude.exe", "--channels", "plugin:chat", ppid=TARGET, started=200.0)
    assert _refusal(below, terminal, channel).kind == p.MESSAGING


def test_a_sessions_leftover_is_recognised_by_what_it_inherited():
    leftover = {**EDITOR, "ppid": 77}
    assert _refusal(leftover, env=["PATH", "APP_LAUNCHER_SESSION_ID"]).kind == p.SESSION
    assert _refusal(leftover, env=["CLAUDE_CODE_ENABLE_TELEMETRY"]) is None


def test_the_working_folder_counts():
    assert _refusal(EDITOR, cwd=f"{ROOT}/app-launcher").kind == p.LAUNCHER
    assert _refusal(EDITOR, cwd=f"{ROOT}/photo-tool").kind == p.FLEET_APP


@pytest.mark.parametrize("target, reading", [
    ({**EDITOR, "args": None}, {}), ({**EDITOR, "exe": None}, {}), (EDITOR, {"cwd": None}), (EDITOR, {"env": None}),
    (EDITOR, {"listening": None}), (EDITOR, {"fleet_known": False}), ({**EDITOR, "ppid": None}, {}),
])
def test_an_owner_that_could_not_be_read_is_refused(target, reading):
    assert _refusal(target, **reading).kind == p.UNKNOWN_OWNER


def test_an_unreadable_parent_makes_the_owner_unknown():
    parent = {**_row(400, "mystery.exe", started=50.0), "args": None}
    assert _refusal({**EDITOR, "ppid": 400}, parent).kind == p.UNKNOWN_OWNER


def test_another_process_on_the_same_pid_is_refused():
    reading = p.Reading([SHELL, EDITOR], "/home/me", [], {}, set(), 9999, True)
    assert p.refusal(TARGET, 99.0, reading).kind == p.GONE
