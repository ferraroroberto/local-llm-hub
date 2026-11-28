"""The listener scan as Windows, macOS and Linux print it.

Each test feeds the one parser in ``src/process/server_process.py`` that
platform's recorded ``psutil``, ``netstat`` or ``lsof`` shape; nothing runs.
"""

from __future__ import annotations

from types import SimpleNamespace

import psutil
import pytest

from src.process import server_process

WIN32_NETSTAT = """
Active Connections

  Proto  Local Address          Foreign Address        State           PID
  TCP    0.0.0.0:8000           0.0.0.0:0              LISTENING       4120
  TCP    127.0.0.1:8086         0.0.0.0:0              LISTENING       5300
  TCP    127.0.0.1:8000         127.0.0.1:50000        TIME_WAIT       0
  TCP    127.0.0.1:50001        127.0.0.1:8000         ESTABLISHED     6000
  TCP    [::]:8000              [::]:0                 LISTENING       4120
"""
# `lsof -FpPn`: macOS prints a wildcard as `*` and brackets an IPv6 address.
DARWIN_LSOF = "p4120\nf5\nPTCP\nn*:8000\nf6\nPTCP\nn[::1]:8000\np5300\nf3\nPTCP\nn127.0.0.1:8086\n"
LINUX_LSOF = "p4120\nf7\nPTCP\nn*:8000\np5300\nf3\nPTCP\nn[::]:8086\n"
OUTPUT = {"win32": ("netstat", WIN32_NETSTAT), "darwin": ("lsof", DARWIN_LSOF), "linux": ("lsof", LINUX_LSOF)}


def _platform(monkeypatch, platform: str, connections) -> None:
    monkeypatch.setattr(server_process, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(psutil, "net_connections", connections)


def _refused(**_kwargs):
    raise psutil.AccessDenied()


def _command(monkeypatch, expected: str, stdout: str, returncode: int = 0, stderr: str = "") -> None:
    def run(command, **_kwargs):
        assert command[0] == expected
        return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)

    monkeypatch.setattr(server_process.subprocess, "run", run)


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_a_refused_psutil_scan_reads_that_platforms_command(monkeypatch, platform):
    _platform(monkeypatch, platform, _refused)
    _command(monkeypatch, *OUTPUT[platform])

    assert server_process.snapshot_listening_pids() == {8000: [4120], 8086: [5300]}


def test_a_partial_darwin_scan_keeps_the_rows_it_printed(monkeypatch):
    """lsof exits non-zero for sockets it may not see, with the ones it may still on stdout."""
    _platform(monkeypatch, "darwin", _refused)
    _command(monkeypatch, "lsof", DARWIN_LSOF, returncode=1, stderr="lsof: WARNING: can't stat() a file system")

    assert server_process.find_port_pids(8086) == [5300]


def test_linux_sockets_without_a_pid_fall_back_to_lsof(monkeypatch):
    """Linux psutil lists another user's listener with no PID: not the same as nothing listening."""
    hidden = SimpleNamespace(status=psutil.CONN_LISTEN, laddr=SimpleNamespace(port=8000), pid=None)
    _platform(monkeypatch, "linux", lambda **_kwargs: [hidden])
    _command(monkeypatch, "lsof", LINUX_LSOF)

    assert server_process.find_port_pids(8000) == [4120]


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_a_missing_command_is_unknown_not_empty(monkeypatch, platform):
    def missing(command, **_kwargs):
        raise FileNotFoundError(command[0])

    _platform(monkeypatch, platform, _refused)
    monkeypatch.setattr(server_process.subprocess, "run", missing)

    assert server_process.snapshot_listening_pids() is None


@pytest.mark.parametrize("platform, command, returncode, stderr", [
    ("win32", "netstat", 1, ""),
    ("darwin", "lsof", 1, "lsof: unknown TCP state name: X"),
    ("linux", "lsof", 1, "lsof: unknown TCP state name: X"),
    ("darwin", "lsof", -9, ""),
    ("linux", "lsof", -9, ""),
])
def test_a_failed_command_with_no_rows_is_unknown_not_empty(monkeypatch, caplog, platform, command, returncode, stderr):
    _platform(monkeypatch, platform, _refused)
    _command(monkeypatch, command, "", returncode=returncode, stderr=stderr)

    assert server_process.snapshot_listening_pids() is None
    assert "could not be determined" in caplog.text


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_an_lsof_that_matched_nothing_is_empty_not_unknown(monkeypatch, platform):
    """lsof exits 1 with nothing on either stream when no socket matches."""
    _platform(monkeypatch, platform, _refused)
    _command(monkeypatch, "lsof", "", returncode=1)

    assert server_process.snapshot_listening_pids() == {}
