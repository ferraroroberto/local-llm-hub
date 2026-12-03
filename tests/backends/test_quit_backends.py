"""Tray Quit stops this checkout's model servers; a hub restart keeps them.

The platform tests drive a fake ``psutil.Process`` with the paths Windows, macOS
and Linux show. The live tests run a real listening process as the only registry
row, with this checkout's root pointed at a temp folder, so no real server can
be selected.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Dict, Iterator, List

import psutil
import pytest

os.environ.setdefault("LOCAL_LLM_HUB_HOST", "tower")

from src.model_registry import Model  # noqa: E402
from src.no_window import NO_WINDOW  # noqa: E402
from src.process import backend_process as bp  # noqa: E402
from src.process import quit_backends, server_process  # noqa: E402
from src.process.process_supervisor import OutcomeKind, ProcessOutcome  # noqa: E402
from tray import tray as tray_mod  # noqa: E402

ROOTS = {"win32": r"C:\work\local-llm-hub", "darwin": "/Users/u/work/local-llm-hub", "linux": "/srv/local-llm-hub"}
LLAMA = {
    "win32": r"C:\work\local-llm-hub\vendor\llama.cpp\llama-server.exe",
    "darwin": "/Users/u/work/local-llm-hub/vendor/llama.cpp/llama-server",
    "linux": "/srv/local-llm-hub/vendor/llama.cpp/llama-server",
}
PYTHON = {"win32": r"C:\Python314\python.exe", "darwin": "/opt/homebrew/bin/Python", "linux": "/usr/bin/python3.14"}


def _llama(port: int = 9124) -> Model:
    return Model(id="m_llama", display_name="m-llama", backend="openai", engine="llama-server", port=port)


def _tts(port: int = 9125) -> Model:
    return Model(id="m_tts", display_name="m-tts", backend="tts", engine="tts-server", port=port)


class FakeProcess:
    def __init__(self, pid: int, exe: str, cmdline: List[str], cwd: str = "", children: tuple = (),
                 denied: bool = False) -> None:
        self.pid, self._exe, self._cmdline, self._cwd = pid, exe, cmdline, cwd
        self._children, self._denied = list(children), denied
        self.killed = False

    def exe(self):
        if self._denied:
            raise psutil.AccessDenied(self.pid)
        return self._exe

    def cmdline(self):
        return self._cmdline

    def cwd(self):
        return self._cwd

    def children(self, recursive=False):
        return self._children

    def status(self):
        return psutil.STATUS_RUNNING

    def create_time(self):
        return 1000.0

    def is_running(self):
        return not self.killed

    def kill(self):
        self.killed = True


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch):
    monkeypatch.setattr(bp, "_STATES", {})


def _fake_table(monkeypatch, *procs: FakeProcess) -> Dict[int, FakeProcess]:
    table = {p.pid: p for p in procs}
    monkeypatch.setattr(psutil, "pid_exists", lambda pid: pid in table)
    monkeypatch.setattr(psutil, "Process", lambda pid: table[pid])
    return table


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_a_loading_server_under_the_hub_is_found_and_a_helper_is_not(monkeypatch, platform):
    monkeypatch.setattr(bp, "local_models", lambda: [_llama(), _tts()])
    loading_llama = FakeProcess(11, LLAMA[platform], [LLAMA[platform], "--port", "9124"])
    loading_tts = FakeProcess(12, PYTHON[platform], ["python", "-m", "src.tts_server", "--model-id", "m_tts"])
    helper = FakeProcess(13, PYTHON[platform], ["python", "-m", "scripts.install_llama_cpp"])
    other_port = FakeProcess(14, LLAMA[platform], [LLAMA[platform], "--port", "1"])
    hub = FakeProcess(10, PYTHON[platform], [], children=(loading_llama, loading_tts, helper, other_port))
    _fake_table(monkeypatch, hub, loading_llama, loading_tts, helper, other_port)

    assert quit_backends.hub_model_servers(10) == [loading_llama, loading_tts]
    assert quit_backends.hub_model_servers(None) == []


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
@pytest.mark.parametrize("where, stopped, problems", [("ours", ["m_llama"], 0), ("sibling", [], 0), ("denied", [], 0)])
def test_only_a_server_of_this_checkout_is_stopped(monkeypatch, platform, where, stopped, problems):
    root = ROOTS[platform]
    # A sibling worktree's path starts with this root's text, so only a separator tells them apart.
    base = root if where == "ours" else root + "-wt-9"
    exe = LLAMA[platform].replace(root, base)
    proc = FakeProcess(21, exe, [exe], cwd=base, denied=where == "denied")
    _fake_table(monkeypatch, proc)
    monkeypatch.setattr(bp, "PROJECT_ROOT", root)
    monkeypatch.setattr(bp, "local_models", lambda: [_llama()])
    monkeypatch.setattr(server_process, "snapshot_listening_pids", lambda: {9124: [21]})
    killed: List[int] = []
    monkeypatch.setattr(bp, "kill_pid", lambda pid: (killed.append(pid), (True, "killed"))[1])

    result = quit_backends.stop_model_servers([])

    assert result.stopped == stopped
    assert len(result.problems) == problems
    assert killed == ([21] if stopped else [])


def test_a_server_whose_owner_cannot_be_read_is_left_and_reported(monkeypatch):
    proc = FakeProcess(21, LLAMA["linux"], [])
    _fake_table(monkeypatch, proc)
    monkeypatch.setattr(bp, "local_models", lambda: [_llama()])
    monkeypatch.setattr(server_process, "snapshot_listening_pids", lambda: {9124: [21]})
    monkeypatch.setattr(bp, "repo_tie", lambda pid: None)
    monkeypatch.setattr(bp, "kill_pid", lambda pid: pytest.fail("killed an unconfirmed process"))

    result = quit_backends.stop_model_servers([])

    assert result.stopped == []
    assert "could not confirm" in result.problems[0]


def test_an_unreadable_port_table_is_reported_and_loading_servers_still_stop(monkeypatch):
    monkeypatch.setattr(server_process, "snapshot_listening_pids", lambda: None)
    loading = FakeProcess(31, "", [])

    result = quit_backends.stop_model_servers([loading])

    assert loading.killed
    assert "may still be running" in result.problems[0]


# --------------------------------------------------------------------------- #
# The tray's own paths against a real listening process
# --------------------------------------------------------------------------- #
class _StoppedHub:
    """The hub child the tray spawned, already gone once stopped."""

    def __init__(self, stop_kind: OutcomeKind = OutcomeKind.STOPPED) -> None:
        self.stop_kind = stop_kind

    def pid(self):
        return None

    def is_running(self):
        return True

    def stop(self):
        return ProcessOutcome(self.stop_kind, self.stop_kind.value)

    def start(self):
        return ProcessOutcome(OutcomeKind.STARTED, "started")

    def wait_ready(self, timeout_s):
        return True


def _app(monkeypatch, hub: _StoppedHub) -> tray_mod.TrayApp:
    app = object.__new__(tray_mod.TrayApp)
    app.cfg = tray_mod.TrayConfig()
    app.hub = hub
    app._icon = None
    app._stop_event = threading.Event()
    app._quit_requested = False
    app.notes = []
    app._notify = lambda title, message: app.notes.append(message)
    app._update_menu = lambda: None
    # _shutdown ends with os._exit, which would end the test run.
    monkeypatch.setattr(tray_mod.os, "_exit", lambda code: None)
    return app


@pytest.fixture
def server(monkeypatch, tmp_path: Path) -> Iterator[psutil.Process]:
    """A real listening process that is the registry's only row, inside a throwaway root."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    script = tmp_path / "server.py"
    script.write_text(textwrap.dedent(f"""
        import socket, time
        s = socket.socket()
        s.bind(("127.0.0.1", {port}))
        s.listen()
        time.sleep(120)
    """), encoding="utf-8")
    monkeypatch.setattr(bp, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(bp, "local_models", lambda: [_tts(port)])
    parent = subprocess.Popen(
        [sys.executable, str(script)], cwd=str(tmp_path),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW,
    )
    started: List[psutil.Process] = [psutil.Process(parent.pid)]
    try:
        deadline = time.monotonic() + 30
        while True:
            pids = (server_process.snapshot_listening_pids() or {}).get(port)
            if pids:
                break
            assert time.monotonic() < deadline, "the throwaway server did not listen"
            time.sleep(0.1)
        # A Windows venv's python is a redirector, so the listener may be its child.
        listener = psutil.Process(pids[0])
        started.append(listener)
        yield listener
    finally:
        for proc in started:
            try:
                proc.kill()
            except psutil.NoSuchProcess:
                pass


def _gone(proc: psutil.Process) -> bool:
    _, alive = psutil.wait_procs([proc], timeout=10)
    return not alive


def test_quit_stops_the_model_server(monkeypatch, server):
    app = _app(monkeypatch, _StoppedHub())

    app._handle_event(tray_mod.EVT_QUIT)
    app._shutdown()

    assert _gone(server), f"Quit left the model server running: {app.notes}"
    assert app.notes == []


def test_restarting_the_hub_keeps_the_model_server(monkeypatch, server):
    app = _app(monkeypatch, _StoppedHub())
    monkeypatch.setattr(tray_mod.time, "sleep", lambda s: None)

    app._restart_worker()

    assert server.is_running()
    assert app.notes[-1] == "✅ restarted"


def test_a_tray_loop_that_ends_without_quit_keeps_the_model_server(monkeypatch, server):
    _app(monkeypatch, _StoppedHub())._shutdown()

    assert server.is_running()


def test_quit_leaves_the_servers_of_a_hub_it_does_not_own(monkeypatch, server):
    app = _app(monkeypatch, _StoppedHub(OutcomeKind.NOT_OWNER))

    app._handle_event(tray_mod.EVT_QUIT)
    app._shutdown()

    assert server.is_running()
    assert "model servers left running" in app.notes[0]
