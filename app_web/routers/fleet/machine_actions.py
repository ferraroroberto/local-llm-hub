"""Guarded machine actions (docs/operations/machine-actions.md).

  * ``GET  /admin/api/machines/actions``: the newest audit entries and the day's cap.
  * ``POST /admin/api/machines/actions/dry-run``: ``{action, target}``; names
    everything the action takes down and returns a single-use ``confirm``.
  * ``POST /admin/api/machines/actions/run``: ``{action, target, confirm}``; acts,
    re-reads the machine and answers ``confirmed``, ``not confirmed`` or ``failed``.

Who may call is ``app_web/action_access.py``, applied by the bearer middleware.
"""

from __future__ import annotations

from typing import Any, Awaitable, Dict

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app_web.middleware import require_authenticated
from src.health.actions import runner
from src.health.actions.errors import ActionRefused
from src.host_profile import resolve

router = APIRouter(dependencies=[Depends(require_authenticated)])


class DryRun(BaseModel):
    action: str
    target: Dict[str, Any] = Field(default_factory=dict)


class Run(DryRun):
    confirm: str


async def _answer(work: Awaitable[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        return {"host_id": resolve().id, **await work}
    except ActionRefused as exc:
        raise HTTPException(status_code=exc.status, detail={"refused": exc.kind, "reason": exc.reason}) from exc


@router.get("/api/machines/actions")
async def machine_actions_log() -> Dict[str, Any]:
    """What was done, for whom and how it ended. An entry nobody closed is ``not confirmed``."""
    return await _answer(runner.RUNNER.log())


@router.post("/api/machines/actions/dry-run")
async def machine_action_dry_run(body: DryRun) -> Dict[str, Any]:
    """Name what the action would take down, and issue its confirm. Changes nothing."""
    return await _answer(runner.RUNNER.dry_run(body.action, body.target))


@router.post("/api/machines/actions/run")
async def machine_action_run(body: Run, request: Request) -> Dict[str, Any]:
    """Carry out a dry-run action once. Can take minutes for a Docker restart."""
    caller = getattr(request.state, "action_caller", "unknown")
    return await _answer(runner.RUNNER.run(body.action, body.target, body.confirm, caller))
