"""What the tray's Quit stops besides the hub: every model server of this checkout.

The tray stops the hub with ``TerminateProcess``, so the hub's own shutdown
handler never runs and its model servers would outlive Quit. The tray calls this
instead, in its own process. A restart never comes here: the servers stay up for
the next hub to inherit.

Left running: another app's server on a shared port (voice-transcriber's
whisper-server), a server not confirmed as this checkout's, and the services that
are not model servers (AgentsView, Docker Desktop).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import List, Optional

import psutil

from src.model_registry import SPAWNABLE_BACKENDS, Model
from src.process import backend_process as bp
from src.process import server_process
from src.process.process_supervisor import OutcomeKind

logger = logging.getLogger(__name__)


@dataclass
class QuitStop:
    """What the stop did; ``problems`` holds everything that could not be done or checked."""

    stopped: List[str] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)


def _names_the_model(model: Model, cmdline: List[str]) -> bool:
    """Whether a command line is the one the hub starts this row's server with."""
    pairs = set(zip(cmdline, cmdline[1:]))
    return ("--port", str(model.port)) in pairs or ("--model-id", model.id) in pairs


def hub_model_servers(hub_pid: Optional[int]) -> List[psutil.Process]:
    """The model servers under the running hub, including one still loading.

    A loading server holds no port yet, so only the parent chain finds it: read
    this before the hub is stopped, while that chain is whole.
    """
    if hub_pid is None:
        return []
    try:
        children = psutil.Process(hub_pid).children(recursive=True)
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError) as exc:
        logger.warning("⚠️ quit: could not list the hub's processes: %s", exc)
        return []
    models = [m for m in bp.local_models() if m.backend in SPAWNABLE_BACKENDS and m.port]
    servers: List[psutil.Process] = []
    for child in children:
        try:
            cmdline = list(child.cmdline() or [])
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
        if any(_names_the_model(m, cmdline) and bp.holder_confirmed(m, child.pid) for m in models):
            servers.append(child)
    return servers


def stop_model_servers(loading: List[psutil.Process]) -> QuitStop:
    """Stop this checkout's model servers. Call only once the hub is gone.

    ``loading`` is :func:`hub_model_servers`' earlier read; whatever of it still
    runs after the by-port pass is stopped by its process handle.
    """
    result = QuitStop()
    if server_process.snapshot_listening_pids() is None:
        result.problems.append("could not read the listening ports, so model servers may still be running")
    else:
        bp.inherit_running_backends()
        for model_id in bp.running_backends():
            pid = bp.pid(model_id)
            ours = bp.repo_tie(pid)
            if ours is None:
                result.problems.append(f"{model_id}: PID {pid} left running, could not confirm it is ours")
            if not ours:
                continue
            outcome = bp.stop(model_id)
            if outcome.kind is OutcomeKind.STOPPED:
                result.stopped.append(model_id)
            elif outcome.kind is not OutcomeKind.NOT_RUNNING:
                result.problems.append(f"{model_id}: {outcome.detail}")
    for proc in loading:
        try:
            if proc.is_running():
                proc.kill()
        except psutil.NoSuchProcess:
            pass
        except (psutil.AccessDenied, OSError) as exc:
            result.problems.append(f"PID {proc.pid}: {exc}")
    for line in result.problems:
        logger.warning("⚠️ quit: %s", line)
    return result
