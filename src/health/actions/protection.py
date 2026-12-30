"""What a machine action may never stop, and why.

The list is code with no setting behind it, so no config edit can open it.
:func:`refusal` is a pure function of one reading of the machine: every reading
it needs and did not get is itself a refusal, because a process nobody could
identify may be the one that keeps the machine reachable.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Collection, Dict, List, Mapping, NamedTuple, Optional, Sequence

from src.diagnostics import ownership
from src.diagnostics.attribution import fleet_folder
from src.health.processes.process_table import SAME_START_S

LAUNCHER, HUB, SESSION, MESSAGING = "app-launcher", "hub", "agent-session", "messaging-session"
REMOTE_ACCESS, WINDOWS, DOCKER_WSL = "remote-access", "windows", "docker-wsl"
FLEET_APP, UNKNOWN_OWNER, GONE = "fleet-app", "unknown-owner", "gone"

REASONS = {
    LAUNCHER: "it belongs to App Launcher or App Launcher Lite, whose session hosts hold every running session",
    HUB: "it belongs to this hub or hub-lite, or is one of their model or audio servers",
    SESSION: "it is an agent session, its terminal, or something a session started",
    MESSAGING: "it belongs to a messaging channel session",
    REMOTE_ACCESS: "it is Tailscale, cloudflared or SSH, which keep the machine reachable",
    WINDOWS: "it is part of the operating system",
    DOCKER_WSL: "Docker and WSL processes are never stopped one by one; use the Docker and WSL actions",
    FLEET_APP: "it is a fleet app, which is closed through the app itself",
    GONE: "no process has that pid and start time any more",
}

_CHECKOUTS = {LAUNCHER: re.compile(r"(?:^|[/\"\s=])app-launcher(?:-lite)?(?:-wt-[^/\"\s]+)?(?:[/\"\s]|$)"),
              HUB: re.compile(r"(?:^|[/\"\s=])local-llm-hub(?:-lite)?(?:-wt-[^/\"\s]+)?(?:[/\"\s]|$)")}
_MODEL_SERVERS = frozenset({"llama-server", "whisper-server", "parakeet-server", "piper"})
_REMOTE_ACCESS = re.compile(r"^(tailscale.*|cloudflared.*|ssh|sshd.*|ssh-agent|ssh-pageant|sftp-server)$")
_DOCKER_WSL = re.compile(r"^(docker.*|com\.docker.*|containerd.*|vmmem.*|wsl.*)$")
_DOCKER_WSL_PATHS = ("/docker/docker/", "/program files/wsl/")
_WINDOWS_NAMES = frozenset({"memcompression", "msmpeng", "nissrv", "mpdefendercoreservice"})
_OS_PATHS = ("/system/", "/usr/bin/", "/usr/sbin/", "/usr/libexec/", "/usr/lib/systemd/", "/lib/systemd/", "/sbin/",
             "/bin/", "/library/apple/")
# Set by a harness or by App Launcher in what a session starts, and inherited from there, so they
# still tell a session's leftover once every process above it has exited. User-wide settings of the
# same families (CLAUDE_CODE_ENABLE_TELEMETRY and the like) are set everywhere and prove nothing.
_SESSION_ENV = frozenset({"APP_LAUNCHER_SESSION_ID", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT",
                          "CLAUDE_PID", "CODEX_THREAD_ID", "CODEX_SANDBOX"})
# What a whole process tree is protected for: stopping the terminal above or a helper beside one of these takes it down.
_TREE_KINDS = frozenset({LAUNCHER, HUB, SESSION, MESSAGING, REMOTE_ACCESS})


class Refusal(NamedTuple):
    """Why an action is refused: the protected class (or the missing fact) and a sentence."""

    kind: str
    reason: str


@dataclass(frozen=True)
class Reading:
    """One reading of the machine around one process. ``None`` is a read that failed."""

    rows: Sequence[Dict[str, Any]]  # process_table.read_rows()
    cwd: Optional[str]
    env: Optional[Collection[str]]  # the names of its environment variables
    listening: Optional[Mapping[int, Collection[int]]]  # {pid: ports}
    model_ports: Collection[int]
    hub_pid: int
    fleet_known: bool  # whether the fleet's folder could be established
    system_root: Optional[str] = os.environ.get("SystemRoot")


def _slashed(text: str) -> str:
    return text.replace("\\", "/").lower()


def _name(row: Dict[str, Any]) -> str:
    return str(row["name"]).lower().removesuffix(".exe")


def _kind(row: Dict[str, Any], session: bool, reading: Reading) -> Optional[str]:
    """The protected class ``row`` belongs to on its own evidence, or ``None``."""
    args: List[str] = row["args"] or []
    name, exe = _name(row), _slashed(row["exe"] or "")
    text = _slashed(" ".join([row["exe"] or "", *args]))
    if session:
        return MESSAGING if "--channels" in args else SESSION
    if _REMOTE_ACCESS.match(name):
        return REMOTE_ACCESS
    if _DOCKER_WSL.match(name) or any(part in exe for part in _DOCKER_WSL_PATHS):
        return DOCKER_WSL
    for kind, checkout in _CHECKOUTS.items():
        if checkout.search(text):
            return kind
    ports = (reading.listening or {}).get(row["pid"], ())
    if row["pid"] == reading.hub_pid or name in _MODEL_SERVERS or any(p in reading.model_ports for p in ports):
        return HUB
    root = _slashed(reading.system_root).rstrip("/") + "/" if reading.system_root else None
    if (ownership.is_os_process(row["name"]) or name in _WINDOWS_NAMES or row["pid"] <= 4
            or (root is not None and exe.startswith(root)) or exe.startswith(_OS_PATHS)):
        return WINDOWS
    return None


def is_kept_program(name: str) -> bool:
    """Whether a program inside a WSL distribution is an agent session or remote access."""
    return ownership.is_session({"name": name}) or _REMOTE_ACCESS.match(name.lower()) is not None


def _refuse(kind: str, detail: str = "") -> Refusal:
    return Refusal(kind, f"Refused: {REASONS[kind]}{detail}")


def _unknown(what: str) -> Refusal:
    return Refusal(UNKNOWN_OWNER, f"Refused: its owner is unknown because {what}")


def _unread(row: Dict[str, Any], line: ownership.Lineage, reading: Reading) -> Optional[Refusal]:
    """The first fact the judgement rests on that could not be read."""
    missing = [
        (row["exe"] is None or row["args"] is None, "its path or command line could not be read"),
        (reading.cwd is None, "its working folder could not be read"),
        (reading.env is None, "its environment could not be read"),
        (line.end == "unknown" or not line.readable, "a process above it could not be read"),
        (reading.listening is None, "the listening ports could not be read"),
        (not reading.fleet_known, "the fleet's folder could not be established"),
    ]
    return next((_unknown(what) for failed, what in missing if failed), None)


def refusal(pid: int, started_at: float, reading: Reading) -> Optional[Refusal]:
    """Why ``pid`` must not be stopped, or ``None`` when nothing protects it."""
    by_pid = {r["pid"]: {**r, "cmdline": " ".join(r["args"]) if r["args"] else None} for r in reading.rows}
    row = by_pid.get(pid)
    if row is None or row["started_at"] is None or abs(row["started_at"] - started_at) >= SAME_START_S:
        return _refuse(GONE)
    lines = ownership.lineages(list(by_pid.values()))
    kinds = {p: _kind(r, ownership.is_session(r), reading) for p, r in by_pid.items()}
    line = lines[pid]
    if any(kinds[p] == MESSAGING for p in line.pids):
        return _refuse(MESSAGING)
    if kinds[pid] is not None:
        return _refuse(kinds[pid])
    if line.session is not None:
        return _refuse(SESSION)
    folder = _slashed(reading.cwd or "") + "/"
    for kind, checkout in _CHECKOUTS.items():
        if checkout.search(folder):
            return _refuse(kind)
    # A session's own terminal and its helpers sit above or beside it, not below.
    top = line.pids[-1]
    neighbour = next((p for p, other in lines.items() if other.pids[-1] == top and kinds[p] in _TREE_KINDS), None)
    if neighbour is not None:
        kind = kinds[neighbour]
        return _refuse(kind, f" (it shares a process tree with {by_pid[neighbour]['name']}, pid {neighbour})")
    if reading.env is not None and _SESSION_ENV & set(reading.env):
        return _refuse(SESSION)
    if fleet_folder(folder) or ownership.resolve(list(by_pid.values()), lambda _pid: None)[pid]["class"] == ownership.FLEET:
        return _refuse(FLEET_APP)
    return _unread(row, line, reading)
