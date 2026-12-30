"""Stop one flagged process: never its tree, never a protected one."""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

import psutil

from src.concurrency.pools import ACTION, run_on
from src.fleet_paths import fleet_root
from src.health.actions import protection
from src.health.actions.errors import ActionRefused
from src.health.actions.plan import CONFIRMED, FAILED, NOT_CONFIRMED, Outcome, Plan
from src.health.processes import process_flags, process_table
from src.health.processes.process_table import SAME_START_S
from src.model_registry import all_models

logger = logging.getLogger(__name__)

_EXIT_WAIT_S = 10.0


def _environment(pid: int) -> Optional[List[str]]:
    try:
        return list(psutil.Process(pid).environ())
    except (psutil.Error, OSError):
        return None


def _listening() -> Optional[Dict[int, List[int]]]:
    out: Dict[int, List[int]] = {}
    try:
        for conn in psutil.net_connections("tcp"):
            if conn.status == psutil.CONN_LISTEN and conn.pid:
                out.setdefault(conn.pid, []).append(conn.laddr.port)
    except (psutil.Error, OSError):
        return None
    return out


def read_machine(pid: int) -> protection.Reading:
    """Everything the protection list judges ``pid`` on. Blocking."""
    models = all_models()
    return protection.Reading(
        rows=process_table.read_rows(), cwd=process_table.cwd_of(pid), env=_environment(pid), listening=_listening(),
        model_ports={p for m in models for p in (m.port, m.internal_port) if p}, hub_pid=os.getpid(),
        fleet_known=fleet_root().path is not None)


def parse_target(target: Dict[str, Any]) -> Dict[str, Any]:
    pid, started_at = target.get("pid"), target.get("started_at")
    if (not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0
            or not isinstance(started_at, (int, float)) or isinstance(started_at, bool)):
        raise ActionRefused("bad-target", "The target needs the pid and started_at of a flagged process", 422)
    return {"pid": pid, "started_at": float(started_at)}


async def plan(target: Dict[str, Any]) -> Plan:
    """What stopping ``target`` would do; refuses a protected, unknown or unflagged process."""
    pid, started_at = target["pid"], target["started_at"]
    try:
        reading = await run_on(ACTION, read_machine, pid)
    except OSError as exc:
        raise ActionRefused(protection.UNKNOWN_OWNER, "Refused: the process table could not be read", 503) from exc
    refused = protection.refusal(pid, started_at, reading)
    if refused is not None:
        raise ActionRefused(refused.kind, refused.reason)
    flags = await process_flags.current()
    entry = next((f for f in flags["flagged"] or [] if f["pid"] == pid
                  and f["started_at"] is not None and abs(f["started_at"] - started_at) < SAME_START_S), None)
    if entry is None:
        blind = f" ({flags['reason']})" if flags["reason"] else ""
        raise ActionRefused("not-flagged", f"Refused: it is not flagged as stuck, runaway or orphaned{blind}")
    row = next(r for r in reading.rows if r["pid"] == pid)
    children = [r["name"] for r in reading.rows if r["ppid"] == pid and (r["started_at"] or 0) >= started_at]
    notes = [flag["reason"] for flag in entry["flags"]]
    if children:
        notes.append(f"Keeps running without its parent: {', '.join(sorted(children))}")
    return Plan([f"{row['name']} (pid {pid}, {row['memory_mb'] or 0:,.0f} MB)"], notes, key=[pid, started_at])


def stop(pid: int, started_at: float) -> Outcome:
    """Stop exactly the process that started at ``started_at``, and re-read whether it is gone. Blocking."""
    try:
        proc = psutil.Process(pid)
        if abs(proc.create_time() - started_at) >= SAME_START_S:
            raise ActionRefused("pid-reused", "Refused: that pid now belongs to another process")
        # psutil compares the start time once more inside this call.
        proc.terminate()
    except psutil.NoSuchProcess as exc:
        raise ActionRefused(protection.GONE, "Refused: the process ended before it was stopped") from exc
    except psutil.AccessDenied:
        return Outcome(FAILED, "The operating system did not allow the hub to stop it")
    try:
        proc.wait(_EXIT_WAIT_S)
    except (psutil.Error, OSError) as exc:
        logger.info("ℹ️ machine action: pid %s has not exited yet: %s", pid, type(exc).__name__)
    try:
        rows = process_table.read_rows(commands=False)
    except OSError:
        return Outcome(NOT_CONFIRMED, "It was asked to stop, but the process table could not be read afterwards")
    if any(r["pid"] == pid and abs((r["started_at"] or 0) - started_at) < SAME_START_S for r in rows):
        return Outcome(NOT_CONFIRMED, f"It was asked to stop and is still there after {_EXIT_WAIT_S:.0f} s")
    return Outcome(CONFIRMED, "The process is gone")


async def perform(target: Dict[str, Any], _plan: Plan) -> Outcome:
    return await run_on(ACTION, stop, target["pid"], target["started_at"])
