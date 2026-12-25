"""Unit tests for ``ProcessSupervisor.stop_popen``: terminate, then kill.

No console control event is sent. Every caller spawns its child with
``CREATE_NO_WINDOW``, so the child has a console of its own that a
``CTRL_BREAK_EVENT`` never reaches, and from a console-less caller the failed
send itself can break the stop.

Fakes a ``subprocess.Popen``-shaped object rather than spawning a real
process: the escalation *sequencing* is what's under test, and a fake keeps
this deterministic and platform-independent to run.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading

import pytest

from src.process.process_supervisor import (
    OutcomeKind,
    ProcessOutcome,
    ProcessSupervisor,
)

# What CPython 3.12.3 / 3.13.0 raise from ``os.kill(pid, CTRL_BREAK_EVENT)``
# when the caller has no console (a pythonw tray): the failed console event
# leaves an exception set, which surfaces as this ``SystemError``.
_PENDING_EXC = "<built-in function kill> returned a result with an exception set"


class _FakePopen:
    """Records calls; ``dies_after`` names which call makes ``wait()`` succeed."""

    def __init__(self, *, dies_after: str) -> None:
        self.dies_after = dies_after
        self.calls: list[str] = []
        self._alive = True

    def send_signal(self, _sig) -> None:
        self.calls.append("send_signal")
        raise SystemError(_PENDING_EXC)

    def terminate(self) -> None:
        self.calls.append("terminate")
        if self.dies_after == "terminate":
            self._alive = False

    def kill(self) -> None:
        self.calls.append("kill")
        self._alive = False

    def wait(self, timeout: float) -> None:
        self.calls.append("wait")
        if self._alive:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_stop_terminates_without_a_console_signal(monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    proc = _FakePopen(dies_after="terminate")

    outcome = ProcessSupervisor.stop_popen(proc, terminate_timeout=5, kill_timeout=5)

    assert outcome == ProcessOutcome(OutcomeKind.STOPPED, "stopped")
    assert proc.calls == ["terminate", "wait"]


def test_escalates_to_kill_as_last_resort(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    proc = _FakePopen(dies_after="kill")

    outcome = ProcessSupervisor.stop_popen(proc, terminate_timeout=5, kill_timeout=5)

    assert outcome == ProcessOutcome(OutcomeKind.STOPPED, "stopped")
    assert proc.calls == ["terminate", "wait", "kill", "wait"]


# --------------------------------------------------------------------------- #
# Typed outcomes: each kind keeps the detail text logs, toasts and older peers
# already see — the kind is the contract, the detail stays byte-identical.
# --------------------------------------------------------------------------- #
class _SpawnedProc:
    pid = 4321


def _supervisor(monkeypatch, *, running=False, reachable=False, build=None, ext_pid=None):
    from pathlib import Path

    from src.process import process_supervisor as ps

    recorded: list = []
    monkeypatch.setattr(ps.subprocess, "Popen", lambda *a, **k: _SpawnedProc())

    def default_build():
        return ps.SpawnSpec(cmd=["x"], cwd=Path("."), env={}, stdout=None, stderr=None)

    return ProcessSupervisor(
        already_running=lambda: running,
        reachable=lambda: reachable,
        external_pid=lambda: ext_pid,
        build_spawn_spec=build or default_build,
        set_process=recorded.append,
        adopt_message="adopted external instance",
    ), recorded


def test_start_outcome_kinds_keep_their_detail_text(monkeypatch):
    sup, _ = _supervisor(monkeypatch, running=True)
    assert sup.start() == ProcessOutcome(OutcomeKind.ALREADY_RUNNING, "already running")

    sup, _ = _supervisor(monkeypatch, reachable=True, ext_pid=99)
    assert sup.start() == ProcessOutcome(OutcomeKind.ADOPTED, "adopted external instance (PID 99)", 99)

    sup, _ = _supervisor(monkeypatch, reachable=True)
    assert sup.start() == ProcessOutcome(OutcomeKind.ADOPTED, "adopted external instance")

    def missing_binary():
        raise RuntimeError("llama-server binary not found")

    sup, recorded = _supervisor(monkeypatch, build=missing_binary)
    assert sup.start() == ProcessOutcome(
        OutcomeKind.LAUNCH_FAILED, "failed to launch: llama-server binary not found")
    assert recorded == []

    sup, recorded = _supervisor(monkeypatch)
    assert sup.start() == ProcessOutcome(OutcomeKind.STARTED, "started (pid=4321)", 4321)
    assert len(recorded) == 1


def test_stop_failure_keeps_its_detail_text(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")

    class _Stuck:
        def terminate(self):
            raise PermissionError("access denied")

    outcome = ProcessSupervisor.stop_popen(_Stuck(), terminate_timeout=1, kill_timeout=1)
    assert outcome == ProcessOutcome(OutcomeKind.STOP_FAILED, "error stopping: access denied")


def test_ok_and_converged_are_derived_from_the_kind():
    ok = {OutcomeKind.STARTED, OutcomeKind.ADOPTED, OutcomeKind.STOPPED}
    converged = ok | {OutcomeKind.ALREADY_RUNNING, OutcomeKind.NOT_RUNNING}
    for kind in OutcomeKind:
        outcome = ProcessOutcome(kind, "x")
        assert outcome.ok is (kind in ok)
        assert outcome.converged is (kind in converged)


def test_backend_start_and_stop_refusals_keep_their_detail_text(monkeypatch):
    from src.process import backend_process as bp

    monkeypatch.setattr(bp, "resolve_model_by_id", lambda mid: None)
    assert bp.start("ghost") == ProcessOutcome(
        OutcomeKind.NOT_ENABLED, "model 'ghost' not enabled on this host")
    assert bp.stop("never-started-model") == ProcessOutcome(OutcomeKind.NOT_RUNNING, "not running")


def test_a_logged_spawn_keeps_the_traceback_in_the_capped_file(tmp_path):
    from src.process import process_supervisor as ps

    log = tmp_path / "server.log"
    spawned: list = []
    spec = ps.SpawnSpec(
        cmd=[sys.executable, "-c", "raise RuntimeError('forced server error')"],
        cwd=tmp_path,
        env=dict(os.environ),
        log_path=log,
    )
    supervisor = ps.ProcessSupervisor(
        already_running=lambda: False,
        reachable=lambda: False,
        external_pid=lambda: None,
        build_spawn_spec=lambda: spec,
        set_process=spawned.append,
        adopt_message="adopted",
    )
    assert supervisor.start().kind is ps.OutcomeKind.STARTED
    spawned[0].wait(timeout=30)
    for thread in threading.enumerate():
        if thread.name == f"server-log-{spawned[0].pid}":
            thread.join(timeout=30)

    text = log.read_text(encoding="utf-8", errors="replace")
    assert "Traceback (most recent call last)" in text
    assert "RuntimeError: forced server error" in text
    assert "exited with code 1" in text
