"""The process and listener scans of ``attribution`` and the portable capture, per platform.

Both read the same ``psutil`` shapes, one on the hub and one on a machine with
no checkout, so each fake is run through both. No live process is read.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from src.diagnostics import attribution

ROOT = Path(__file__).resolve().parents[2]


def _portable():
    spec = importlib.util.spec_from_file_location("portable_capture_platforms", ROOT / "scripts/portable_capture.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PORTABLE = _portable()
SCANS = {
    "src/diagnostics/attribution.py": (attribution.scan_processes, attribution.scan_listening_ports),
    "scripts/portable_capture.py": (PORTABLE._scan_processes, PORTABLE._scan_ports),
}

# (name, cmdline, exe, listen address) as each platform's psutil reports a server.
SERVERS = {
    "win32": ("llama-server.exe", [r"C:\llama\llama-server.exe", "--port", "8088"],
              r"C:\llama\llama-server.exe", "0.0.0.0"),
    # macOS: another user's command line is refused, the executable path stays readable.
    "darwin": ("rapportd", None, "/usr/libexec/rapportd", "::"),
    "linux": ("llama-server", ["/srv/llama/llama-server", "--port", "8088"], "/srv/llama/llama-server", "127.0.0.1"),
}


def _fake_processes(monkeypatch, *infos):
    monkeypatch.setattr(psutil, "process_iter", lambda _fields, ad_value=None: [
        SimpleNamespace(info=info) for info in infos])


def _listener(pid, address, port=8088, status=psutil.CONN_LISTEN):
    return SimpleNamespace(status=status, laddr=SimpleNamespace(ip=address, port=port), pid=pid, type=1)


@pytest.mark.parametrize("module", sorted(SCANS))
@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_each_platforms_server_is_listed_with_its_listener(monkeypatch, module, platform):
    name, cmdline, exe, address = SERVERS[platform]
    _fake_processes(monkeypatch, {"pid": 4120, "name": name, "cmdline": cmdline, "exe": exe})
    monkeypatch.setattr(psutil, "net_connections", lambda kind: [
        _listener(4120, address), _listener(4120, address, port=50_000, status=psutil.CONN_ESTABLISHED)])
    scan_processes, scan_ports = SCANS[module]

    processes = scan_processes()
    rows, denied = scan_ports(processes)

    assert processes[0]["cmdline"] == (" ".join(cmdline) if cmdline else exe)
    assert denied is False
    assert [(r["port"], r["pid"], r["name"], r["address"]) for r in rows] == [(8088, 4120, name, address)]


@pytest.mark.parametrize("module", sorted(SCANS))
def test_a_darwin_listener_scan_refused_without_root_is_blind_not_empty(monkeypatch, module):
    def refused(kind):
        raise psutil.AccessDenied()

    monkeypatch.setattr(psutil, "net_connections", refused)

    assert SCANS[module][1]([]) == ([], True)


@pytest.mark.parametrize("module", sorted(SCANS))
def test_a_linux_listener_of_another_user_is_kept_with_no_owner(monkeypatch, module):
    monkeypatch.setattr(psutil, "net_connections", lambda kind: [_listener(None, "0.0.0.0", port=22)])

    (row,), denied = SCANS[module][1]([])

    assert (row["port"], row["pid"], row["name"], denied) == (22, None, "", False)


@pytest.mark.parametrize("module", sorted(SCANS))
def test_the_win32_idle_placeholder_is_not_a_process(monkeypatch, module):
    _fake_processes(monkeypatch, {"pid": 0, "name": "System Idle Process"})

    assert SCANS[module][0]() == []
