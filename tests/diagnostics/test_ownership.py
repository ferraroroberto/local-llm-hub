"""Process ownership (src/diagnostics/ownership.py) on synthetic process tables."""

from __future__ import annotations

import json

import pytest

from src.diagnostics import attribution, ownership

# The first fleet root the committed rules name, spelled as Windows prints it.
ROOT = json.loads(attribution.DEFAULT_RULES_PATH.read_text(encoding="utf-8"))["fleet_roots"][0]
WIN_ROOT = ROOT.replace("/", "\\").upper()


@pytest.fixture(autouse=True)
def _windows_rules(monkeypatch):
    """The committed Windows rules, whatever OS runs the test."""
    attribution.set_platform("windows")
    yield
    attribution.set_platform(None)


def _row(pid, ppid, name, cmdline=None, *, started=None, exe=None):
    return {"pid": pid, "ppid": ppid, "name": name, "started_at": float(pid if started is None else started),
            "exe": exe, "cmdline": cmdline}


EXPLORER = _row(10, 5, "explorer.exe", "C:/Windows/explorer.exe")  # its own parent has exited, as on Windows
HOST = _row(20, 10, "python.exe", f"{ROOT}/app-launcher/.venv/Scripts/python.exe -m host")
SESSION = _row(30, 20, "claude.exe", "claude --resume")


def _resolve(*rows, cwd=lambda _pid: None):
    return ownership.resolve([EXPLORER, HOST, SESSION, *rows], cwd)


def test_a_tool_with_no_fleet_path_belongs_to_the_lane_that_started_it():
    shell = _row(40, 30, "bash.exe", "bash -c gate")
    gate = _row(50, 40, "python.exe", f"{ROOT}/sample-app-wt-77/.venv/Scripts/python.exe -m gate")
    tool = _row(60, 50, "semgrep.exe", "C:/tools/semgrep.exe scan")
    owner = _resolve(shell, gate, tool)[60]
    assert owner["class"] == "fleet" and owner["evidence"] == "agent session"
    assert owner["lane"] == {"session_pid": 30, "repo": "sample-app", "issue": 77}


def test_a_session_is_placed_by_its_working_directory_not_by_what_launched_it():
    child = _row(40, 30, "bash.exe", "bash -c ls")
    placed = _resolve(child, cwd=lambda pid: rf"{WIN_ROOT}\sample-tasks" if pid == 30 else None)
    assert placed[40]["lane"] == {"session_pid": 30, "repo": "sample-tasks", "issue": None}
    unplaced = _resolve(child)[40]
    assert unplaced["class"] == "fleet" and unplaced["lane"]["repo"] is None


def test_the_outermost_session_is_the_lane():
    nested = _row(40, 30, "codex.exe", "codex exec")
    assert _resolve(nested, _row(50, 40, "rg.exe", "rg x"))[50]["lane"]["session_pid"] == 30


def test_a_harness_that_runs_inside_node_is_a_session():
    node = _row(40, 10, "node.exe", "node C:/npm/node_modules/@openai/codex/bin/codex.js")
    assert _resolve(node)[40]["lane"]["session_pid"] == 40


def test_a_child_of_a_fleet_app_is_fleet_without_a_lane():
    owner = _resolve(_row(40, 20, "ffmpeg.exe", "ffmpeg -i x"))[40]
    assert (owner["class"], owner["repo"], owner["lane"], owner["evidence"]) == (
        "fleet", "app-launcher", None, "parent chain")


def test_a_chain_read_up_to_the_desktop_with_nothing_fleet_on_it_is_non_fleet():
    owner = _resolve(_row(40, 10, "notepad.exe", "notepad"))[40]
    assert (owner["class"], owner["parent"]) == ("non-fleet", "running")


@pytest.mark.parametrize("name", ["explorer.exe", "svchost.exe", "csrss.exe", "Secure System"])
def test_an_operating_system_process_is_non_fleet_even_with_its_parent_gone_and_nothing_readable(name):
    assert _resolve(_row(40, 999, name))[40]["class"] == "non-fleet"


def test_a_leftover_whose_parent_is_gone_is_unknown():
    owner = _resolve(_row(40, 999, "sleep.exe", "sleep 900"))[40]
    assert (owner["class"], owner["parent"], owner["evidence"]) == ("unknown", "gone", None)


def test_a_known_app_with_a_broken_chain_keeps_its_app_and_stays_unknown():
    owner = _resolve(_row(40, 999, "chrome.exe", "C:/x/chrome.exe"))[40]
    assert (owner["class"], owner["app"]) == ("unknown", "chrome")


def test_a_reused_parent_pid_is_not_followed():
    """The process now holding the parent's pid started after the child, so it cannot be its parent."""
    orphan = _row(40, 20, "sleep.exe", "sleep 900", started=1)
    assert (_resolve(orphan)[40]["class"], _resolve(orphan)[40]["parent"]) == ("unknown", "gone")


def test_an_unreadable_process_on_the_chain_makes_the_owner_unknown():
    opaque = _row(40, 10, "mystery.exe")
    owners = _resolve(opaque, _row(50, 40, "tool.exe", "tool"))
    assert owners[40]["class"] == owners[50]["class"] == "unknown"


def test_an_unread_parent_or_a_loop_ends_as_unknown():
    unread = _row(40, None, "tool.exe", "tool")
    a, b = _row(50, 60, "a.exe", "a", started=5), _row(60, 50, "b.exe", "b", started=5)
    owners = _resolve(unread, a, b)
    assert [owners[p]["class"] for p in (40, 50, 60)] == ["unknown"] * 3
    assert owners[40]["parent"] == "unknown"


def test_only_the_folder_name_is_taken_from_a_command_line():
    assert attribution.fleet_folder(f'git -C "{ROOT}/sample-tasks" push --token=abc') == "sample-tasks"
    assert attribution.attribute("git.exe", rf"git -C {WIN_ROOT}\sample-tasks-wt-5 status --x secret") == "sample-tasks"
    assert attribution.fleet_folder("C:/Windows/notepad.exe") is None


@pytest.mark.parametrize("folder,expected", [
    ("sample-app-wt-77", ("sample-app", 77)), ("sample-app-wt-spike", ("sample-app", None)), ("sample-app", ("sample-app", None))])
def test_worktree_folder_names(folder, expected):
    assert ownership.split_worktree(folder) == expected
