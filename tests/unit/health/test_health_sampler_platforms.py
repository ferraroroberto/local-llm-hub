"""One health sample on faked Windows, macOS and Linux process and socket probes.

``psutil``, ``win_probe`` and ``sys`` are replaced on the sampler module alone,
so the sample never reads this machine's processes or sockets.
"""

from __future__ import annotations

from types import SimpleNamespace

import psutil

from src.health import sampler

GIB = 1024 ** 3


def _info(**fields):
    base = {"pid": 4120, "name": "llama-server", "create_time": 10.0, "num_fds": 12, "num_threads": 4,
            "memory_info": SimpleNamespace(rss=2 * 1024 ** 2)}
    return SimpleNamespace(info={**base, **fields})


def _socket(port, remote=True, status=psutil.CONN_ESTABLISHED):
    return SimpleNamespace(laddr=SimpleNamespace(port=port), raddr=("x",) if remote else (), status=status)


def _fake_os(monkeypatch, platform, *, processes=(), connections=lambda _kind: [], native=None):
    monkeypatch.setattr(sampler, "_port_range", None)
    monkeypatch.setattr(sampler, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(sampler, "win_probe", native or SimpleNamespace(available=lambda: False))
    monkeypatch.setattr(sampler, "psutil", SimpleNamespace(
        AccessDenied=psutil.AccessDenied, CONN_TIME_WAIT=psutil.CONN_TIME_WAIT,
        process_iter=lambda _attrs: list(processes), net_connections=connections,
        virtual_memory=lambda: SimpleNamespace(available=8 * GIB, total=16 * GIB),
        disk_usage=lambda _path: SimpleNamespace(free=50 * GIB, total=100 * GIB),
        boot_time=lambda: 0.0))


def test_win32_reads_the_native_process_table_and_range(monkeypatch):
    native = SimpleNamespace(
        available=lambda: True,
        dynamic_port_range=lambda: (50_000, 50_099),
        process_table=lambda: [{"pid": 4120, "create_time": 10, "name": "python.exe", "handles": 900,
                                "private_bytes": 3 * 1024 ** 2, "threads": 8}],
        gui_resources=lambda _pids: {4120: (5, 6)},
        performance_info=lambda: {"physical_total_bytes": 16 * GIB, "commit_bytes": 4 * GIB,
                                  "commit_limit_bytes": 32 * GIB, "paged_pool_bytes": GIB,
                                  "nonpaged_pool_bytes": GIB, "handle_count": 100_000},
    )
    _fake_os(monkeypatch, "win32", native=native, connections=lambda _kind: [_socket(50_001)])

    sample = sampler.take_sample()

    (row,) = sample["processes"]
    assert (row["handles"], row["gdi"], row["user"]) == (900, 5, 6)
    assert sample["probes"]["performance"] == "ok"
    assert sample["system"]["ephemeral_ports_total"] == 100 and sample["system"]["ephemeral_ports_used"] == 1


def test_darwin_reports_a_refused_socket_table_and_keeps_refused_process_fields_none(monkeypatch):
    def refused(_kind):
        raise psutil.AccessDenied()

    # Another user's process: psutil returns None for what it may not read.
    hidden = _info(name=None, num_fds=None, num_threads=None, memory_info=None)
    _fake_os(monkeypatch, "darwin", processes=[hidden], connections=refused)

    sample = sampler.take_sample()

    assert sample["probes"]["tcp"] == "denied" and sample["probes"]["performance"] == "unsupported"
    assert "ephemeral_ports_percent" not in sample["system"]
    assert sample["processes"] == []  # no metric to rank a process by, so none is listed
    assert sampler._ephemeral_range() == sampler._DEFAULT_PORT_RANGE


def test_linux_reads_file_descriptors_and_the_proc_port_range(monkeypatch):
    monkeypatch.setattr(sampler, "Path", lambda _p: SimpleNamespace(read_text=lambda: "32768\t60999\n"))
    table = [_socket(40_000), _socket(8000, remote=False, status=psutil.CONN_LISTEN)]
    _fake_os(monkeypatch, "linux", processes=[_info()], connections=lambda _kind: table)

    sample = sampler.take_sample()

    (row,) = sample["processes"]
    assert (row["handles"], row["memory_mb"], row["gdi"]) == (12, 2.0, None)
    assert sample["system"]["ephemeral_ports_total"] == 60_999 - 32_768 + 1
    assert sample["system"]["ephemeral_ports_used"] == 1
