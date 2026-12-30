"""Docker's and WSL's health reading. Every command is a fake runner: no test asks the real engine."""

from __future__ import annotations

import json
import subprocess

import pytest

from src.health.probes import docker_wsl
from src.health.probes.docker_wsl import Reply

HEADER = "  NAME              STATE           VERSION\n"
RUNNING = HEADER + "* docker-desktop    Running         2\n  Ubuntu 24.04      Stopped         2\n"
STOPPED = HEADER + "* docker-desktop    Stopped         2\n"
PS = "\n".join(json.dumps(r) for r in (
    {"ID": "aa11", "Names": "web-1", "State": "running", "Status": "Up 3 hours (unhealthy)"},
    {"ID": "bb22", "Names": "job-1", "State": "exited", "Status": "Exited (0) 2 days ago"}))
STATS = json.dumps({"ID": "aa11", "CPUPerc": "12.50%", "MemUsage": "1.5GiB / 15GiB"})
TIMED_OUT = Reply(problem="docker ps did not answer in 10 s")


class FakeRun:
    def __init__(self, wsl=Reply(RUNNING), ps=Reply(PS), stats=Reply(STATS)):
        self.replies, self.calls = {"-l": wsl, "ps": ps, "stats": stats}, []

    def __call__(self, argv):
        self.calls.append(argv)
        return self.replies[argv[1]]

    @property
    def asked_docker(self):
        return any(argv[0] == "docker" for argv in self.calls)


@pytest.fixture(autouse=True)
def _on_win32(monkeypatch):
    monkeypatch.setattr(docker_wsl.sys, "platform", "win32")
    monkeypatch.setattr(docker_wsl.shutil, "which", lambda name: name)


def _read(run, vm=lambda: 12_000.0):
    out = docker_wsl.read(run, vm)
    return out["docker"], out["wsl"]


def test_a_running_engine_lists_each_container_with_its_state_and_resources():
    docker, wsl = _read(FakeRun())
    web, job = docker["containers"]
    assert docker["state"] == "running" and docker["reason"] is None
    assert (web["name"], web["state"], web["health"]) == ("web-1", "running", "unhealthy")
    assert web["resources"] == {"state": "ok", "cpu_percent": 12.5, "memory_mb": 1536.0, "memory_limit_mb": 15360.0}
    assert (job["state"], job["health"], job["resources"]) == ("exited", None, None)
    assert wsl["state"] == "running" and wsl["vm"] == {"state": "running", "reason": None, "memory_mb": 12_000.0}
    assert [(d["name"], d["state"], d["default"]) for d in wsl["distros"]] == [
        ("docker-desktop", "running", True), ("Ubuntu 24.04", "stopped", False)]


def test_a_stopped_engine_is_its_own_state_and_is_never_asked():
    run = FakeRun(wsl=Reply(STOPPED))
    docker, wsl = _read(run, vm=lambda: None)
    assert docker == {"state": "stopped", "reason": None, "containers": None}
    assert wsl["state"] == "stopped" and wsl["vm"]["state"] == "stopped"
    assert run.calls == [["wsl.exe", "-l", "-v"]]


@pytest.mark.parametrize("wsl", [
    Reply(problem="wsl.exe -l did not answer in 10 s"),
    Reply("something else entirely\nnot a table\n"),
    Reply(HEADER + "* docker-desktop    Läuft         2\n"),
    Reply(HEADER + "* Ubuntu    Stopped         2\n"),
])
def test_docker_is_unknown_and_not_asked_unless_wsl_says_it_runs(wsl):
    run = FakeRun(wsl=wsl)
    docker, _ = _read(run)
    assert docker["state"] == "unknown" and docker["reason"] and docker["containers"] is None
    assert not run.asked_docker


def test_a_wsl_listing_that_timed_out_is_unknown_with_no_distributions():
    _, wsl = _read(FakeRun(wsl=Reply(problem="wsl.exe -l did not answer in 10 s")), vm=lambda: None)
    assert wsl["state"] == "unknown" and wsl["distros"] is None and "did not answer" in wsl["reason"]
    assert wsl["vm"]["state"] == "unknown" and wsl["vm"]["memory_mb"] is None


@pytest.mark.parametrize("ps", [TIMED_OUT, Reply("not json")])
def test_an_engine_that_does_not_answer_is_unknown_never_an_empty_list(ps):
    docker, _ = _read(FakeRun(ps=ps))
    assert docker["state"] == "unknown" and docker["containers"] is None and docker["reason"]


def test_containers_whose_resources_timed_out_keep_their_state_and_say_so():
    docker, _ = _read(FakeRun(stats=Reply(problem="docker stats did not answer in 10 s")))
    assert docker["state"] == "running" and "did not answer" in docker["reason"]
    assert docker["containers"][0]["resources"]["state"] == "unknown"
    assert docker["containers"][0]["resources"]["memory_mb"] is None


def test_a_running_distribution_without_its_virtual_machine_is_not_confirmed():
    def unreadable():
        raise OSError("0xC0000001")

    for vm in (lambda: None, unreadable):
        _, wsl = _read(FakeRun(), vm=vm)
        assert wsl["vm"]["state"] == "unknown" and wsl["vm"]["reason"]


def test_nothing_installed_is_not_a_failed_read(monkeypatch):
    monkeypatch.setattr(docker_wsl.shutil, "which", lambda _name: None)
    docker, wsl = _read(docker_wsl.run_command)
    assert docker["state"] == wsl["state"] == "not_installed"
    empty = Reply("no distributions. Wsl/WSL_E_DEFAULT_DISTRO_NOT_FOUND", problem="wsl.exe -l failed with exit code 1")
    _, wsl = _read(FakeRun(wsl=empty), vm=lambda: None)
    assert wsl["state"] == "stopped" and wsl["distros"] == []


def test_the_runner_reports_a_timeout_and_an_exit_code_apart(monkeypatch):
    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("docker", 10)

    monkeypatch.setattr(docker_wsl.subprocess, "run", timeout)
    assert docker_wsl.run_command(["docker", "ps"]).problem == "docker ps did not answer in 10 s"
    failed = subprocess.CompletedProcess([], 1, "", "C:/private/path refused")
    monkeypatch.setattr(docker_wsl.subprocess, "run", lambda *_a, **_k: failed)
    assert docker_wsl.run_command(["docker", "ps"]).problem == "docker ps failed with exit code 1"


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_off_windows_both_are_unsupported_and_nothing_is_run(monkeypatch, platform):
    monkeypatch.setattr(docker_wsl.sys, "platform", platform)
    run = FakeRun()
    docker, wsl = _read(run)
    assert docker["state"] == wsl["state"] == wsl["vm"]["state"] == "unsupported" and not run.calls
