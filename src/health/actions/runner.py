"""The guarded path every machine action takes: dry run, confirm, audit entry, action, re-read.

Nothing here knows what an action does. It holds the rules they share: a confirm is
single-use and bound to one target, the plan is built again before acting and must
not have changed, the audit entry is written first, and Docker and WSL restarts are
capped per day.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from typing import Any, Awaitable, Callable, Dict, NamedTuple, Optional, Set

from src.concurrency.pools import ACTION, run_on
from src.health import settings
from src.health.actions import docker_wsl_actions as dw
from src.health.actions import process_stop
from src.health.actions.audit import MAX_RESTARTS_PER_DAY, AuditLog, CapReached
from src.health.actions.confirms import CONFIRM_TTL_S, ConfirmStore
from src.health.actions.errors import ActionRefused
from src.health.actions.plan import CONFIRMED, NOT_CONFIRMED, Outcome, Plan
from src.health.probes import docker_wsl
from src.health.processes import process_list
from src.health.resources.resource_alert import AlertGate
from src.health.resources.resource_store import ResourceStore
from src.host_profile import resolve

logger = logging.getLogger(__name__)

Target = Dict[str, Any]


class Action(NamedTuple):
    parse: Callable[[Target], Target]
    plan: Callable[[Target], Awaitable[Plan]]
    perform: Callable[[Target, Plan], Awaitable[Outcome]]
    capped: bool  # counts toward the day's Docker and WSL restarts


def _named(field: str) -> Callable[[Target], Target]:
    def parse(target: Target) -> Target:
        name = target.get(field)
        if not isinstance(name, str) or not name.strip():
            raise ActionRefused("bad-target", f"The target needs a {field}", 422)
        return {field: name.strip()}

    return parse


def _whole(_target: Target) -> Target:
    return {}


ACTIONS: Dict[str, Action] = {
    "stop-process": Action(process_stop.parse_target, process_stop.plan, process_stop.perform, False),
    "wsl-terminate": Action(_named("distro"), dw.plan_wsl_terminate, dw.perform_wsl_terminate, True),
    "wsl-shutdown": Action(_whole, dw.plan_wsl_shutdown, dw.perform_wsl_shutdown, True),
    "docker-restart": Action(_whole, dw.plan_docker_restart, dw.perform_docker_restart, True),
    "container-restart": Action(_named("container"), dw.plan_container_restart, dw.perform_container_restart, True),
    "docker-prune": Action(_whole, dw.plan_docker_prune, dw.perform_docker_prune, False),
}


def _send_cap_alert() -> None:
    """One message per alert cooldown, through the resource watch's own transport. Blocking."""
    condition = {"key": "machine_actions_cap", "state": "alert",
                 "reason": f"{MAX_RESTARTS_PER_DAY} Docker or WSL restarts in 24 hours did not settle it; "
                           "the hub refuses more until one is a day old"}
    try:
        AlertGate(ResourceStore()).process([condition], settings.load()["resource"]["alert"], now=time.time(),
                                           host_label=resolve().id)
    except (sqlite3.Error, OSError) as exc:
        logger.warning("⚠️ machine action: the cap alert could not be sent: %s", exc)


class ActionRunner:
    """One per hub process; at most one action runs at a time."""

    def __init__(self, audit: Optional[AuditLog] = None, confirms: Optional[ConfirmStore] = None,
                 alert: Callable[[], None] = _send_cap_alert, actions: Optional[Dict[str, Action]] = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._audit = audit or AuditLog()
        self._confirms = confirms or ConfirmStore()
        self._alert, self._actions, self._clock = alert, actions or ACTIONS, clock
        self._busy: Optional[str] = None
        self._tasks: Set["asyncio.Task[Dict[str, Any]]"] = set()

    def _lookup(self, name: str, target: Target) -> "tuple[Action, Target]":
        action = self._actions.get(name)
        if action is None:
            raise ActionRefused("unknown-action", f"There is no such action; one of {', '.join(sorted(self._actions))}", 404)
        return action, action.parse(target)

    async def _cap_refusal(self) -> ActionRefused:
        await run_on(ACTION, self._alert)
        return ActionRefused("daily-cap", f"Refused: {MAX_RESTARTS_PER_DAY} Docker or WSL restarts were made in the last "
                                          "24 hours. More restarts will not fix this", 429)

    async def _audited(self, call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return await run_on(ACTION, call, *args, **kwargs)
        except CapReached:
            raise await self._cap_refusal() from None
        except (sqlite3.Error, OSError) as exc:
            logger.warning("⚠️ machine action: the audit log failed, so nothing was done: %s", exc)
            raise ActionRefused("audit-failed", "Refused: the audit log could not be used, so nothing was done", 503) from exc

    async def dry_run(self, name: str, target: Target) -> Dict[str, Any]:
        """What the action would take down, and a confirm for exactly that."""
        action, target = self._lookup(name, target)
        if action.capped and await self._audited(self._audit.restarts_used, self._clock()) >= MAX_RESTARTS_PER_DAY:
            raise await self._cap_refusal()
        plan = await action.plan(target)
        return {"action": name, "target": target, "takes_down": plan.takes_down, "notes": plan.notes,
                "readings": plan.readings, "confirm": self._confirms.issue(name, target, plan.key),
                "expires_in_s": CONFIRM_TTL_S}

    async def run(self, name: str, target: Target, confirm: str, caller: str) -> Dict[str, Any]:
        """Carry out a confirmed action and report what a re-read found."""
        action, target = self._lookup(name, target)
        issued = self._confirms.redeem(confirm, name, target)
        if self._busy is not None:
            raise ActionRefused("busy", f"Refused: {self._busy} is still running. Do a new dry run when it ends")
        self._busy = name
        # A client that hangs up must not leave an action half done and its audit entry open.
        task = asyncio.create_task(self._act(name, action, target, issued.key, caller))
        self._tasks.add(task)
        task.add_done_callback(self._ended)
        return await asyncio.shield(task)

    def _ended(self, task: "asyncio.Task[Dict[str, Any]]") -> None:
        self._busy = None
        self._tasks.discard(task)
        if not task.cancelled():
            task.exception()  # retrieved, for a client that hung up before a refusal

    async def _act(self, name: str, action: Action, target: Target, key: Any, caller: str) -> Dict[str, Any]:
        plan = await action.plan(target)
        if plan.key != key:
            raise ActionRefused("changed", "Refused: what it takes down changed since the dry run. Do a new dry run")
        entry = await self._audited(self._audit.begin, name, target, plan.takes_down, caller,
                                    capped=action.capped, now=self._clock())
        logger.warning("🛠️ machine action %s: %s, for %s: %s", entry, name, caller, "; ".join(plan.takes_down))
        try:
            outcome = await action.perform(target, plan)
        except ActionRefused as exc:
            await self._close(entry, "refused", exc.reason)
            raise
        except Exception as exc:  # noqa: BLE001: whatever broke, the entry must say the end is not known
            logger.exception("❌ machine action %s broke off", entry)
            outcome = Outcome(NOT_CONFIRMED, f"It broke off: {type(exc).__name__}")
        saved = await self._close(entry, outcome.result, outcome.detail)
        process_list.SNAPSHOT.invalidate()
        docker_wsl.SNAPSHOT.invalidate()
        return {"ok": outcome.result == CONFIRMED, "action": name, "target": target, "outcome": outcome.result,
                "detail": outcome.detail, "readings": outcome.readings or {}, "audit_id": entry, "audit_closed": saved}

    async def _close(self, entry: int, outcome: str, detail: str) -> bool:
        logger.info("ℹ️ machine action %s: %s: %s", entry, outcome, detail)
        try:
            await run_on(ACTION, self._audit.finish, entry, outcome, detail, self._clock())
        except (sqlite3.Error, OSError) as exc:
            logger.warning("⚠️ machine action %s: its outcome was not saved: %s", entry, exc)
            return False
        return True

    async def log(self) -> Dict[str, Any]:
        """The newest audit entries and how much of the day's cap is used."""
        entries = await self._audited(self._audit.recent)
        for entry in entries:
            entry["outcome"] = entry["outcome"] or NOT_CONFIRMED
        used = await self._audited(self._audit.restarts_used, self._clock())
        return {"busy": self._busy, "restarts_used": used, "restarts_per_day": MAX_RESTARTS_PER_DAY, "entries": entries}


RUNNER = ActionRunner()
