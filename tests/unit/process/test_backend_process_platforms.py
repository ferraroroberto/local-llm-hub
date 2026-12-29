"""Backend identity as Windows, macOS and Linux report a process.

Every test drives a fake ``psutil.Process`` with the paths that platform shows,
so the macOS and Linux shapes are checked on any machine and nothing is spawned.
"""

from __future__ import annotations

from pathlib import PurePosixPath, PureWindowsPath
from typing import List, Optional

import psutil
import pytest

from src.model_registry import Model
from src.process import backend_process as bp
from src.process import server_process

PID = 4242
ROOTS = {"win32": r"C:\sample\local-llm-hub", "darwin": "/Users/you/work/local-llm-hub", "linux": "/srv/local-llm-hub"}

# (exe, cmdline) of a running llama-server.
LLAMA = {
    "win32": (r"C:\sample\local-llm-hub\vendor\llama.cpp\llama-server.exe",
              [r"C:\sample\local-llm-hub\vendor\llama.cpp\llama-server.exe", "--port", "9124"]),
    "darwin": ("/Users/you/work/local-llm-hub/vendor/llama.cpp/llama-server",
               ["/Users/you/work/local-llm-hub/vendor/llama.cpp/llama-server", "--port", "9124"]),
    "linux": ("/srv/local-llm-hub/vendor/llama.cpp/llama-server",
              ["/srv/local-llm-hub/vendor/llama.cpp/llama-server", "--port", "9124"]),
}
# A Python-hosted engine: the exe is never the venv path it was launched by. Windows reports the
# base interpreter behind the venv redirector; a macOS framework Python re-executes into Python.app.
PYTHON_HOSTED = {
    "win32": (r"C:\Python314\python.exe",
              [r"C:\sample\local-llm-hub\.venv\Scripts\python.exe", "-m", "src.tts_server"]),
    "darwin": ("/opt/homebrew/Cellar/python@3.14/3.14.0/Frameworks/Python.framework/Versions/3.14/"
               "Resources/Python.app/Contents/MacOS/Python",
               ["/Users/you/work/local-llm-hub/.venv/bin/python", "-m", "src.tts_server"]),
    "linux": ("/usr/bin/python3.14", ["/srv/local-llm-hub/.venv/bin/python", "-m", "src.tts_server"]),
}


class FakeProcess:
    def __init__(self, exe: str = "", cmdline: Optional[List[str]] = None, cwd: str = "",
                 status: str = psutil.STATUS_RUNNING, denied: tuple = ()) -> None:
        self._values = {"exe": exe, "cmdline": cmdline or [], "cwd": cwd, "status": status, "create_time": 1000.0}
        self._denied = denied

    def _read(self, field: str):
        if field in self._denied:
            raise psutil.AccessDenied(PID)
        return self._values[field]

    def exe(self):
        return self._read("exe")

    def cmdline(self):
        return self._read("cmdline")

    def cwd(self):
        return self._read("cwd")

    def status(self):
        return self._read("status")

    def create_time(self):
        return self._read("create_time")


def _model(engine: str = "llama-server") -> Model:
    return Model(id="m_platform", display_name="m-platform", backend="openai", engine=engine, port=9124)


def _fake_process(monkeypatch, proc: FakeProcess) -> None:
    monkeypatch.setattr(psutil, "pid_exists", lambda _pid: True)
    monkeypatch.setattr(psutil, "Process", lambda _pid: proc)


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch):
    monkeypatch.setitem(bp._STATES, "m_platform", bp._BackendState())


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_each_platforms_backend_binary_is_confirmed(monkeypatch, platform):
    _fake_process(monkeypatch, FakeProcess(*LLAMA[platform]))
    assert bp.holder_confirmed(_model(), PID) is True

    _fake_process(monkeypatch, FakeProcess(*PYTHON_HOSTED[platform]))
    assert bp.holder_confirmed(_model(engine="tts-server"), PID) is True
    assert bp.holder_confirmed(_model(), PID) is False


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_a_refused_read_is_unconfirmed_and_a_refused_cmdline_still_confirms(monkeypatch, platform):
    """macOS and Linux refuse another user's process: that is "not established", never "not ours"."""
    exe, cmdline = LLAMA[platform]
    _fake_process(monkeypatch, FakeProcess(exe, cmdline, denied=("exe",)))
    assert bp.holder_confirmed(_model(), PID) is None

    _fake_process(monkeypatch, FakeProcess(exe, cmdline, denied=("cmdline",)))
    assert bp.holder_confirmed(_model(), PID) is True


@pytest.mark.parametrize("platform, vendor", [
    ("win32", PureWindowsPath(r"C:\sample\local-llm-hub\vendor\comfyui")),
    ("darwin", PurePosixPath("/Users/you/work/local-llm-hub/vendor/comfyui")),
    ("linux", PurePosixPath("/srv/local-llm-hub/vendor/comfyui")),
])
def test_comfyui_is_matched_by_its_command_line_when_the_exe_has_moved(monkeypatch, platform, vendor):
    monkeypatch.setattr(bp, "VENDOR_COMFYUI", vendor)
    monkeypatch.setattr(bp, "comfyui_python", lambda: vendor / ".venv" / "python")
    exe, _ = PYTHON_HOSTED[platform]
    comfy = _model(engine="comfyui-server")

    _fake_process(monkeypatch, FakeProcess(exe, [str(vendor / ".venv" / "python"), str(vendor / "main.py")]))
    assert bp.holder_confirmed(comfy, PID) is True

    _fake_process(monkeypatch, FakeProcess(exe, ["python", "elsewhere.py"]))
    assert bp.holder_confirmed(comfy, PID) is False


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_a_listener_found_at_startup_is_inherited(monkeypatch, platform):
    monkeypatch.setattr(bp, "local_models", lambda: [_model()])
    monkeypatch.setattr(server_process, "snapshot_listening_pids", lambda: {9124: [PID]})
    exe, cmdline = LLAMA[platform]
    _fake_process(monkeypatch, FakeProcess(exe, cmdline, cwd=ROOTS[platform], denied=("cmdline",)))
    monkeypatch.setattr(bp, "PROJECT_ROOT", ROOTS[platform])

    assert bp.inherit_running_backends() == 1
    assert bp.pid("m_platform") == PID
    assert bp.inherited_foreign("m_platform") is False


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_a_sibling_repos_server_reads_foreign_and_our_shim_does_not(monkeypatch, platform):
    monkeypatch.setattr(bp, "PROJECT_ROOT", ROOTS[platform])
    bp._STATES["m_platform"].inherited_pid = PID

    ours, our_cmdline = PYTHON_HOSTED[platform]
    _fake_process(monkeypatch, FakeProcess(ours, our_cmdline, denied=("cwd",)))
    assert bp.inherited_foreign("m_platform") is False

    sibling = ROOTS[platform].replace("local-llm-hub", "other-app") if platform != "linux" else "/srv/other-app"
    _fake_process(monkeypatch, FakeProcess(sibling + "/server", [sibling + "/server"], cwd=sibling))
    assert bp.inherited_foreign("m_platform") is True


@pytest.mark.parametrize("platform, status", [
    ("win32", psutil.STATUS_STOPPED), ("darwin", psutil.STATUS_ZOMBIE), ("linux", psutil.STATUS_DEAD),
])
def test_only_a_live_inherited_process_keeps_its_pid(monkeypatch, platform, status):
    """A POSIX zombie or dead entry still has a PID; a Windows process has no such state."""
    monkeypatch.setattr(bp.sys, "platform", platform)
    state = bp._STATES["m_platform"]
    state.inherited_pid = PID
    _fake_process(monkeypatch, FakeProcess(status=status))

    assert bp._inherited_alive(state) is (platform == "win32")
    assert state.inherited_pid == (PID if platform == "win32" else None)
