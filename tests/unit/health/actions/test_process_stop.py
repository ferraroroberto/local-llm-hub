"""Stopping one process: only a flagged one, only the same one, and only a process this test started."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys

import psutil
import pytest

from src.health.actions import process_stop, protection
from src.health.actions.errors import ActionRefused
from src.health.actions.plan import CONFIRMED, NOT_CONFIRMED
from src.no_window import NO_WINDOW


@pytest.fixture
def child():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], creationflags=NO_WINDOW)
    yield proc
    proc.kill()
    proc.wait(10)


def test_it_stops_the_process_it_was_given_and_proves_it(child):
    out = process_stop.stop(child.pid, psutil.Process(child.pid).create_time())
    assert out.result == CONFIRMED and child.wait(10) is not None


def test_a_reused_pid_is_refused_and_left_running(child):
    with pytest.raises(ActionRefused) as caught:
        process_stop.stop(child.pid, psutil.Process(child.pid).create_time() - 5)
    assert caught.value.kind == "pid-reused" and child.poll() is None


def test_a_process_still_listed_afterwards_is_not_confirmed(child, monkeypatch):
    started = psutil.Process(child.pid).create_time()
    monkeypatch.setattr(process_stop.process_table, "read_rows",
                        lambda commands=True: [{"pid": child.pid, "started_at": started}])
    assert process_stop.stop(child.pid, started).result == NOT_CONFIRMED


ROW = {"pid": 500, "ppid": 1, "name": "editor.exe", "started_at": 100.0, "memory_mb": 12.0, "exe": "/apps/editor.exe",
       "args": ["/apps/editor.exe"]}
FLAG = {"pid": 500, "started_at": 100.0, "flags": [{"reason": "hung for 20 min"}]}


def _plan(monkeypatch, flagged, refused=None):
    helper = {**ROW, "pid": 501, "ppid": 500, "name": "helper.exe", "started_at": 200.0}
    reading = protection.Reading([ROW, helper], "/", [], {}, set(), os.getpid(), True)

    async def flags():
        return {"flagged": flagged, "reason": None}

    monkeypatch.setattr(process_stop, "read_machine", lambda _pid: reading)
    monkeypatch.setattr(protection, "refusal", lambda *_args: refused)
    monkeypatch.setattr(process_stop.process_flags, "current", flags)
    return asyncio.run(process_stop.plan({"pid": 500, "started_at": 100.0}))


def test_the_dry_run_names_the_process_its_flag_and_the_children_it_leaves(monkeypatch):
    plan = _plan(monkeypatch, [FLAG])
    assert plan.takes_down == ["editor.exe (pid 500, 12 MB)"]
    assert plan.notes == ["hung for 20 min", "Keeps running without its parent: helper.exe"]


@pytest.mark.parametrize("flagged, refused, kind", [
    ([], None, "not-flagged"), (None, None, "not-flagged"), ([{**FLAG, "started_at": 50.0}], None, "not-flagged"),
    ([FLAG], protection.Refusal(protection.HUB, "no"), protection.HUB),
])
def test_an_unflagged_or_protected_process_is_refused(monkeypatch, flagged, refused, kind):
    with pytest.raises(ActionRefused) as caught:
        _plan(monkeypatch, flagged, refused)
    assert caught.value.kind == kind
