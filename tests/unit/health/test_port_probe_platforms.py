"""The port sample on Windows, macOS and Linux socket tables.

Every test drives a fake table, range source and process lookup, so no socket
is opened and no live process is read.
"""

from __future__ import annotations

from types import SimpleNamespace

import psutil
import pytest

from src.health.ports import port_probe

RANGES = {"tcp": (50_000, 50_099), "udp": (50_000, 50_099)}
NAMES = {4120: "hub", 6000: "client"}


def _row(pid, port, status, remote=None):
    return SimpleNamespace(pid=pid, laddr=SimpleNamespace(port=port), status=status,
                           raddr=SimpleNamespace(port=remote) if remote else ())


def _probe(connections):
    return port_probe.PortProbe(connections, NAMES.get, RANGES)


def _no_file(_path):
    raise AssertionError("only Linux reads /proc")


@pytest.mark.parametrize("platform, expected", [
    ("win32", (1024, 15_000)), ("linux", (32_768, 60_999)), ("darwin", (49_152, 65_535)),
])
def test_each_platform_reads_its_own_dynamic_range(monkeypatch, platform, expected):
    monkeypatch.setattr(port_probe, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(port_probe, "win_probe", SimpleNamespace(dynamic_port_range=lambda _p: (1024, 15_000)))
    proc_file = SimpleNamespace(read_text=lambda: "32768\t60999\n")
    monkeypatch.setattr(port_probe, "Path", (lambda _p: proc_file) if platform == "linux" else _no_file)

    assert port_probe.dynamic_range("tcp") == expected


def test_a_win32_time_wait_socket_has_pid_zero_and_is_placed_on_its_listener():
    table = [_row(4120, 8000, psutil.CONN_LISTEN), _row(0, 50_001, psutil.CONN_TIME_WAIT, remote=8000),
             _row(6000, 50_002, psutil.CONN_ESTABLISHED, remote=8000)]
    out = _probe(lambda protocol: table if protocol == "tcp" else []).snapshot(now=1.0)

    assert out["tcp"]["time_wait"] == 1
    assert out["time_wait_groups"] == [{"port": 8000, "listener": "hub", "pid": 4120, "count": 1}]
    assert [h["pid"] for h in out["holders"]] == [6000]


def test_a_darwin_table_refused_without_root_is_denied_not_empty():
    def refused(_protocol):
        raise psutil.AccessDenied()

    out = _probe(refused).sample(now=1.0)

    assert out["probes"] == {"tcp": "denied", "udp": "denied"}
    assert "tcp" not in out and "udp" not in out and out["holders"] == []


def test_a_linux_socket_of_another_user_counts_as_used_with_no_holder():
    table = [_row(None, 50_001, psutil.CONN_ESTABLISHED), _row(6000, 50_002, psutil.CONN_ESTABLISHED)]
    out = _probe(lambda protocol: table if protocol == "tcp" else []).sample(now=1.0)

    assert out["tcp"]["used"] == 2
    assert [h["pid"] for h in out["holders"]] == [6000]


def test_a_darwin_process_whose_name_is_refused_is_named_by_pid(monkeypatch):
    def refused(pid):
        raise psutil.AccessDenied(pid)

    monkeypatch.setattr(port_probe.psutil, "Process", refused)

    assert port_probe.process_name(4120) == "pid 4120"
