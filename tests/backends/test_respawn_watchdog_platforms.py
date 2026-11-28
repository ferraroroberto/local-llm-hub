"""The respawn watchdog's liveness and port probes on Windows, macOS and Linux.

``os``, ``subprocess``, ``sys`` and ``socket`` are replaced on the watchdog
module alone, so no process is signalled and no port is opened.
"""

from __future__ import annotations

import socket
import subprocess
from types import SimpleNamespace

import pytest

from src import _respawn_watchdog as watchdog

PID = 4242
WIN32_TASKLIST = """
Image Name                     PID Session Name        Session#    Mem Usage
========================= ======== ================ =========== ============
python.exe                    4242 Console                    1     52,340 K
"""
WIN32_TASKLIST_NONE = "INFO: No tasks are running which match the specified criteria.\n"
# (EADDRINUSE, ECONNREFUSED) as each platform numbers them.
SOCKET_ERRNOS = {"win32": (10048, 10061), "darwin": (48, 61), "linux": (98, 111)}


@pytest.mark.parametrize("output, alive", [(WIN32_TASKLIST, True), (WIN32_TASKLIST_NONE, False)])
def test_win32_liveness_reads_tasklist(monkeypatch, output, alive):
    def run(command, **_kwargs):
        assert command == ["tasklist", "/FI", f"PID eq {PID}"]
        return SimpleNamespace(stdout=output)

    monkeypatch.setattr(watchdog, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(watchdog, "subprocess", SimpleNamespace(
        run=run, TimeoutExpired=subprocess.TimeoutExpired, CREATE_NO_WINDOW=0x08000000))

    assert watchdog.is_alive(PID) is alive


@pytest.mark.parametrize("platform", ["darwin", "linux"])
@pytest.mark.parametrize("error, alive", [(None, True), (ProcessLookupError(), False), (PermissionError(), True)])
def test_posix_liveness_sends_signal_zero(monkeypatch, platform, error, alive):
    sent = []

    def kill(pid, sig):
        sent.append((pid, sig))
        if error:
            raise error

    monkeypatch.setattr(watchdog, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(watchdog, "os", SimpleNamespace(kill=kill))

    assert watchdog.is_alive(PID) is alive
    assert sent == [(PID, 0)]


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_each_platforms_socket_errors_read_as_taken_and_unreachable(monkeypatch, platform):
    in_use, refused = SOCKET_ERRNOS[platform]

    class FakeSocket:
        def __init__(self, *_args):
            pass

        def settimeout(self, _timeout):
            pass

        def bind(self, _address):
            raise OSError(in_use, "address already in use")

        def connect(self, _address):
            raise OSError(refused, "connection refused")

        def close(self):
            pass

    monkeypatch.setattr(watchdog, "socket", SimpleNamespace(
        socket=FakeSocket, AF_INET=socket.AF_INET, SOCK_STREAM=socket.SOCK_STREAM))

    assert watchdog.port_is_free(8000) is False
    assert watchdog.port_is_reachable(8000) is False
