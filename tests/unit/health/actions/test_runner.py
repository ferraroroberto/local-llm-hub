"""The guarded path: confirm, re-plan, audit first, daily cap, and an outcome that is a re-read."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from src.health.actions import audit as audit_module
from src.health.actions import runner as runner_module
from src.health.actions.audit import AuditLog
from src.health.actions.confirms import ConfirmStore
from src.health.actions.errors import ActionRefused
from src.health.actions.plan import CONFIRMED, NOT_CONFIRMED, Outcome, Plan
from src.health.actions.runner import Action, ActionRunner


class World:
    """A runner over one fake action, with everything it does recorded."""

    def __init__(self, tmp_path):
        self.path = tmp_path / "actions.sqlite3"
        self.now, self.steady, self.alerts, self.acted = 1_000_000.0, 0.0, 0, []
        self.key, self.result = ["a"], Outcome(CONFIRMED, "done")
        self.runner = self.restarted()

    def restarted(self):
        """A runner as a new hub process would build it, over the same audit file."""
        async def plan(_target):
            return Plan(["thing"], key=list(self.key))

        async def perform(target, _plan):
            self.acted.append((target, AuditLog(self.path).recent()[0]["outcome"]))
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

        def alert():
            self.alerts += 1

        return ActionRunner(AuditLog(self.path), ConfirmStore(lambda: self.steady), alert,
                            {"restart": Action(dict, plan, perform, True), "stop": Action(dict, plan, perform, False)},
                            lambda: self.now)

    def go(self, name="restart", target=None):
        async def both():
            dry = await self.runner.dry_run(name, target or {})
            return await self.runner.run(name, target or {}, dry["confirm"], "this machine")

        return asyncio.run(both())

    def confirm(self, target):
        return asyncio.run(self.runner.dry_run("restart", target))["confirm"]

    def refused(self, call):
        with pytest.raises(ActionRefused) as caught:
            asyncio.run(call)
        return caught.value.kind

    def run(self, target, confirm):
        return self.runner.run("restart", target, confirm, "this machine")


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_a_dry_run_changes_nothing_and_a_confirm_works_once(world):
    confirm = world.confirm({"n": 1})
    assert world.acted == [] and AuditLog(world.path).recent() == []
    assert asyncio.run(world.run({"n": 1}, confirm))["ok"] is True
    assert world.refused(world.run({"n": 1}, confirm)) == "confirm-unknown"
    assert len(world.acted) == 1


def test_a_confirm_is_for_its_own_target_and_two_minutes(world):
    confirm = world.confirm({"n": 1})
    assert world.refused(world.run({"n": 2}, confirm)) == "confirm-mismatch"
    assert world.refused(world.run({"n": 1}, confirm)) == "confirm-unknown"  # the wrong use spent it
    confirm = world.confirm({"n": 1})
    world.steady += 121
    assert world.refused(world.run({"n": 1}, confirm)) == "confirm-expired"
    assert world.acted == []


def test_a_plan_that_changed_since_the_dry_run_is_refused(world):
    confirm = world.confirm({})
    world.key = ["a", "b"]
    assert world.refused(world.run({}, confirm)) == "changed"
    assert world.acted == []


def test_the_audit_entry_is_there_before_the_action_and_closed_after(world):
    out = world.go()
    assert world.acted == [({}, None)]
    entry = AuditLog(world.path).recent()[0]
    assert entry["id"] == out["audit_id"] and entry["outcome"] == CONFIRMED and entry["caller"] == "this machine"


def test_no_audit_entry_no_action(world, monkeypatch):
    confirm = world.confirm({})

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(AuditLog, "begin", broken)
    assert world.refused(world.run({}, confirm)) == "audit-failed"
    assert world.acted == []


def test_the_fourth_restart_in_a_day_is_refused_and_alerts_even_after_a_hub_restart(world):
    held = world.confirm({})
    for _ in range(audit_module.MAX_RESTARTS_PER_DAY):
        world.go()
    assert world.refused(world.run({}, held)) == "daily-cap" and world.alerts == 1
    world.runner = world.restarted()
    assert world.refused(world.runner.dry_run("restart", {})) == "daily-cap" and world.alerts == 2
    assert len(world.acted) == 3
    assert world.go("stop")["ok"] is True  # only Docker and WSL restarts are capped
    world.now += 86_401
    assert world.go()["ok"] is True


def test_an_action_that_breaks_off_is_not_confirmed(world):
    world.result = RuntimeError("boom")
    out = world.go()
    assert out["ok"] is False and out["outcome"] == NOT_CONFIRMED
    assert asyncio.run(world.runner.log())["entries"][0]["outcome"] == NOT_CONFIRMED


def test_an_entry_nobody_closed_reads_not_confirmed(world):
    AuditLog(world.path).begin("restart", {}, [], "this machine", capped=True, now=world.now)
    log = asyncio.run(world.runner.log())
    assert log["entries"][0]["outcome"] == NOT_CONFIRMED and log["restarts_used"] == 1


def test_a_second_action_waits_its_turn(world):
    async def overlap():
        first, second = [(await world.runner.dry_run("stop", {}))["confirm"] for _ in range(2)]
        return await asyncio.gather(world.runner.run("stop", {}, first, "x"), world.runner.run("stop", {}, second, "x"),
                                    return_exceptions=True)

    done, refused = asyncio.run(overlap())
    assert done["ok"] is True and refused.kind == "busy"


def test_the_cap_alert_is_sent_once_per_cooldown(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr("src.health.resources.resource_store.DEFAULT_DB_PATH", tmp_path / "alerts.sqlite3")
    monkeypatch.setattr("src.health.resources.resource_alert.send_via_notify_script",
                        lambda text, _cfg: (sent.append(text), (True, None))[1])
    runner_module._send_cap_alert()
    runner_module._send_cap_alert()
    assert len(sent) == 1 and "3 Docker or WSL restarts" in sent[0]
