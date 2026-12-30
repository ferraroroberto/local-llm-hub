"""Docker and WSL actions over a fake machine: no command here reaches the real ones."""

from __future__ import annotations

import asyncio
import json

import pytest

from src import services
from src.health.actions import docker_wsl_actions as dw
from src.health.actions import protection
from src.health.actions.errors import ActionRefused
from src.health.actions.plan import CONFIRMED, FAILED, NOT_CONFIRMED
from src.health.probes.docker_wsl import Reply


class Machine:
    def __init__(self, monkeypatch):
        self.distros = {"Ubuntu": "running", "docker-desktop": "running"}
        self.containers = {"langfuse-web": "running", "old-job": "exited"}
        self.programs, self.obeys, self.commands, self.boots = "init\nbash\n", True, [], 1
        self.pruned, self.hung = False, False
        monkeypatch.setattr(dw, "_read", self.read)
        monkeypatch.setattr(dw, "_command", self.command)
        monkeypatch.setattr(services, "restart_docker_desktop", self.restart)

    def read(self):
        up = "running" in self.distros.values()
        rows = [{"id": f"id-{n}", "name": n, "state": s} for n, s in self.containers.items()]
        docker = {"state": self.distros["docker-desktop"], "reason": None, "containers": rows}
        if self.hung:
            docker = {"state": "unknown", "reason": "no answer", "containers": None}
        wsl = {"state": "running" if up else "stopped", "reason": None, "vm": {"state": "running" if up else "stopped"},
               "distros": [{"name": n, "state": s} for n, s in self.distros.items()]}
        return {"docker": docker, "wsl": wsl}

    async def restart(self):
        self.hung = not self.obeys
        return {"ok": self.obeys, "steps": [{"name": "docker_engine", "status": "ok", "detail": "started"}]}

    def command(self, argv, timeout_s=0):
        self.commands.append(argv)
        if "ps" in argv and argv[0] == "wsl.exe":
            return Reply(self.programs) if self.programs is not None else Reply(problem="no answer")
        if argv[:2] == ["docker", "inspect"]:
            return Reply(f"boot-{self.boots}\n")
        if argv[:2] == ["docker", "ps"]:
            return Reply("" if self.pruned else json.dumps({"ID": "id-old-job", "Names": "old-job", "Size": "5MB (virtual 1GB)"}))
        if argv[:2] == ["docker", "images"]:
            return Reply("" if self.pruned else json.dumps({"ID": "img", "Size": "20MB"}))
        if argv[:3] == ["docker", "buildx", "du"]:
            return Reply(f"ID RECLAIMABLE\nReclaimable:\t{'0B' if self.pruned else '1.5GB'}\nTotal:\t2GB\n")
        if self.obeys:
            self.boots += argv[:2] == ["docker", "restart"]
            self.pruned = self.pruned or "prune" in argv
            for name in self.distros:
                if argv == ["wsl.exe", "--shutdown"] or argv == ["wsl.exe", "--terminate", name]:
                    self.distros[name] = "stopped"
        return Reply()


@pytest.fixture
def machine(monkeypatch):
    return Machine(monkeypatch)


def _do(plan, perform, target=None):
    async def both():
        planned = await plan(target or {})
        return planned, await perform(target or {}, planned)

    return asyncio.run(both())


def _refused(plan, target=None):
    with pytest.raises(ActionRefused) as caught:
        asyncio.run(plan(target or {}))
    return caught.value.kind


def test_a_wsl_shutdown_names_the_distributions_and_the_containers(machine):
    plan, outcome = _do(dw.plan_wsl_shutdown, dw.perform_wsl_shutdown)
    assert plan.takes_down == ["WSL distribution Ubuntu and everything running in it", "the Docker engine",
                               "container langfuse-web"]
    assert outcome.result == CONFIRMED
    assert _refused(dw.plan_wsl_shutdown) == "not-running"


def test_a_shutdown_that_left_something_up_is_not_confirmed(machine):
    machine.obeys = False
    _plan, outcome = _do(dw.plan_wsl_shutdown, dw.perform_wsl_shutdown)
    assert outcome.result == NOT_CONFIRMED and "Ubuntu" in outcome.detail


def test_one_distribution_is_terminated_and_the_other_stays(machine):
    plan, outcome = _do(dw.plan_wsl_terminate, dw.perform_wsl_terminate, {"distro": "Ubuntu"})
    assert plan.notes == ["Running inside Ubuntu: bash, init"] and outcome.result == CONFIRMED
    assert machine.distros["docker-desktop"] == "running"
    assert _refused(dw.plan_wsl_terminate, {"distro": "Ubuntu"}) == "not-running"
    assert _refused(dw.plan_wsl_terminate, {"distro": "docker-desktop"}) == protection.DOCKER_WSL
    assert _refused(dw.plan_wsl_terminate, {"distro": "Other"}) == "not-found"


@pytest.mark.parametrize("program, kind", [("claude", protection.SESSION), ("sshd", protection.REMOTE_ACCESS)])
def test_a_distribution_holding_a_session_or_remote_access_is_refused(machine, program, kind):
    machine.programs = f"init\n{program}\n"
    assert _refused(dw.plan_wsl_terminate, {"distro": "Ubuntu"}) == kind
    assert _refused(dw.plan_wsl_shutdown) == kind


def test_a_distribution_that_does_not_answer_says_so_and_can_be_terminated(machine):
    machine.programs = None
    plan, outcome = _do(dw.plan_wsl_terminate, dw.perform_wsl_terminate, {"distro": "Ubuntu"})
    assert plan.notes == ["What runs inside Ubuntu could not be read"] and outcome.result == CONFIRMED


def test_a_docker_restart_names_langfuse_and_rereads_the_engine(machine):
    plan, outcome = _do(dw.plan_docker_restart, dw.perform_docker_restart)
    assert plan.takes_down == ["the Docker engine", "container langfuse-web"] and outcome.result == CONFIRMED


def test_a_hung_engine_can_be_restarted_and_an_unread_one_is_not_confirmed(machine):
    machine.hung = True
    plan, outcome = _do(dw.plan_docker_restart, dw.perform_docker_restart)
    assert "could not be listed" in plan.takes_down[1] and outcome.result == CONFIRMED
    machine.obeys = False
    assert _do(dw.plan_docker_restart, dw.perform_docker_restart)[1].result == NOT_CONFIRMED


def test_a_container_restart_is_proven_by_a_new_start_time(machine):
    target = {"container": "langfuse-web"}
    assert _do(dw.plan_container_restart, dw.perform_container_restart, target)[1].result == CONFIRMED
    machine.obeys = False
    assert _do(dw.plan_container_restart, dw.perform_container_restart, target)[1].result == NOT_CONFIRMED
    assert _refused(dw.plan_container_restart, {"container": "nope"}) == "not-found"


def test_a_prune_shows_the_space_first_and_never_touches_volumes(machine):
    plan, outcome = _do(dw.plan_docker_prune, dw.perform_docker_prune)
    assert plan.readings["frees_up_to_bytes"] == 1_525_000_000
    assert plan.takes_down[0] == "stopped container old-job (5.0 MB)"
    assert outcome.result == CONFIRMED and outcome.readings["freed_bytes"] == 1_525_000_000
    assert not any("--volumes" in c or "volume" in c for c in machine.commands)
    assert _refused(dw.plan_docker_prune) == "nothing-to-do"


def test_a_prune_that_left_items_is_not_confirmed(machine):
    machine.obeys = False
    assert _do(dw.plan_docker_prune, dw.perform_docker_prune)[1].result == NOT_CONFIRMED


def test_a_terminate_the_command_refused_failed(machine, monkeypatch):
    monkeypatch.setattr(dw, "_command", lambda argv, timeout_s=0: Reply(problem="wsl.exe --terminate failed"))
    assert _do(dw.plan_wsl_terminate, dw.perform_wsl_terminate, {"distro": "Ubuntu"})[1].result == FAILED


@pytest.mark.parametrize("clean, up_again, ok, forced", [
    (True, False, True, [False]), (False, False, True, [False, True]), (True, True, False, [False])])
def test_the_engine_restart_forces_a_hung_stop_and_is_not_fooled_by_an_engine_that_never_stopped(
        monkeypatch, clean, up_again, ok, forced):
    tried = []

    def stop(_timeout_s, force=False):
        tried.append(force)
        return {"ok": clean or force, "detail": "stop"}

    async def start():
        return {"ok": True, "steps": [{"name": "docker_engine", "status": "skipped" if up_again else "ok", "detail": "x"}]}

    monkeypatch.setattr(services, "_stop_docker_desktop_sync", stop)
    monkeypatch.setattr(services, "start_docker_desktop", start)
    assert asyncio.run(services.restart_docker_desktop())["ok"] is ok and tried == forced
