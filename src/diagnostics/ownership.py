"""Who owns a process: its own path first, then its parent chain.

A tool started from a tools folder (semgrep, a browser, Node) says nothing about
its owner on its own command line, but the process that started it does.
:func:`resolve` walks each process up to the nearest fleet checkout and to the
agent session it belongs to (its *lane*), and answers one of three classes:

* ``fleet``: a fleet checkout or an agent session is on its own path or above it;
* ``non-fleet``: the whole chain up to an operating-system process was read and
  none of it is fleet;
* ``unknown``: anything else. A parent that is gone, a reused parent pid or an
  unreadable command line anywhere on the chain means the owner is not
  established, and that is never reported as ``non-fleet``.

A pure function of the rows it is given, apart from the ``cwd_of`` lookup, which
is asked only about agent sessions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple

from .attribution import UNATTRIBUTED, attribute, fleet_folder

FLEET, NON_FLEET, UNKNOWN = "fleet", "non-fleet", "unknown"

# A process of this name is where a chain ends: the operating system or the
# desktop shell started what is below it, and Windows leaves several of them with
# a parent that has already exited. Command shells are absent on purpose, because
# lanes run through them.
_OS_ROOTS = frozenset({
    "system idle process", "system", "secure system", "registry", "memory compression", "smss.exe", "csrss.exe",
    "wininit.exe", "winlogon.exe", "services.exe", "lsass.exe", "svchost.exe", "explorer.exe",
    "launchd", "kernel_task", "systemd", "init", "kthreadd",
})
_SESSION_NAMES = frozenset({"claude", "codex", "pi", "copilot", "agy", "antigravity", "grok"})
# Harnesses that run as a script inside Node, named by their package folder.
_SESSION_PACKAGES = ("@anthropic-ai/claude-code", "@openai/codex", "@github/copilot", "pi-coding-agent")
_WORKTREE = re.compile(r"^(?P<repo>.+?)-wt-(?P<tail>.+)$")

CwdOf = Callable[[int], Optional[str]]


@dataclass(frozen=True)
class _Own:
    """What one process says about itself."""

    folder: Optional[str]  # the checkout folder its path names
    app: Optional[str]
    session: bool
    os_root: bool
    readable: bool  # its command line was read, or its app is known without it


class Lineage(NamedTuple):
    """One process's chain up to, but not including, an operating-system process."""

    pids: List[int]
    end: str  # ``top`` (read all the way up), ``gone`` (a parent has exited) or ``unknown``
    readable: bool  # every process on the chain says what it is
    session: Optional[int]  # the outermost agent session on it


def _text(row: Dict[str, Any]) -> str:
    return " ".join(part for part in (row.get("exe"), row.get("cmdline")) if part)


def _own(row: Dict[str, Any]) -> _Own:
    name = str(row.get("name") or "")
    lowered = name.lower()
    text = _text(row)
    app = attribute(name, text)
    slashed = text.replace("\\", "/").lower()
    return _Own(
        folder=fleet_folder(text),
        app=None if app == UNATTRIBUTED else app,
        session=lowered.removesuffix(".exe") in _SESSION_NAMES or any(p in slashed for p in _SESSION_PACKAGES),
        os_root=lowered in _OS_ROOTS,
        readable=bool(row.get("cmdline")) or app != UNATTRIBUTED or lowered in _OS_ROOTS,
    )


def is_os_process(name: str) -> bool:
    """Whether ``name`` is an operating-system process, whose parent is often gone by design."""
    return str(name).lower() in _OS_ROOTS


def is_session(row: Dict[str, Any]) -> bool:
    """Whether ``row`` is itself an agent session's process."""
    return _own(row).session


def split_worktree(folder: str) -> Tuple[str, Optional[int]]:
    """``(repo, issue)`` of a checkout folder; ``issue`` only for a ``<repo>-wt-<N>`` worktree."""
    match = _WORKTREE.match(folder)
    if match is None:
        return folder, None
    tail = match["tail"]
    return match["repo"], int(tail) if tail.isdecimal() else None


def _parent(row: Dict[str, Any], by_pid: Dict[int, Dict[str, Any]]) -> Tuple[str, Optional[Dict[str, Any]]]:
    """``(state, row)`` of the parent: ``running``, ``gone``, ``none`` or ``unknown``.

    A process that started after its supposed child only holds the dead parent's
    old pid, so it is ``gone``."""
    ppid = row.get("ppid")
    if ppid is None:
        return "unknown", None
    if ppid == 0:
        return "none", None
    parent = by_pid.get(ppid)
    if parent is None:
        return "gone", None
    if parent.get("started_at") is None or row.get("started_at") is None:
        return "unknown", None
    if parent["started_at"] > row["started_at"]:
        return "gone", None
    return "running", parent


def _chain(row: Dict[str, Any], by_pid: Dict[int, Dict[str, Any]],
           own: Dict[int, _Own]) -> Tuple[List[int], str]:
    """The pids from ``row`` up to, but not including, an operating-system process,
    and how the chain ended (:class:`Lineage`)."""
    pids = [row["pid"]]
    while True:
        if own[row["pid"]].os_root:
            return pids, "top"
        state, parent = _parent(row, by_pid)
        if parent is None:
            return pids, "top" if state == "none" else state
        if parent["pid"] in pids:
            return pids, "unknown"
        if own[parent["pid"]].os_root:
            return pids, "top"
        pids.append(parent["pid"])
        row = parent


def lineages(rows: Sequence[Dict[str, Any]]) -> Dict[int, Lineage]:
    """``{pid: Lineage}`` for the rows :func:`resolve` takes."""
    by_pid = {row["pid"]: row for row in rows}
    own = {pid: _own(row) for pid, row in by_pid.items()}
    out = {}
    for pid, row in by_pid.items():
        pids, end = _chain(row, by_pid, own)
        sessions = [p for p in pids if own[p].session]
        out[pid] = Lineage(pids, end, all(own[p].readable for p in pids), sessions[-1] if sessions else None)
    return out


def resolve(rows: Sequence[Dict[str, Any]], cwd_of: CwdOf) -> Dict[int, Dict[str, Any]]:
    """``{pid: owner}`` for ``rows`` of ``{pid, ppid, name, started_at, exe, cmdline}``.

    An owner is ``{class, app, repo, issue, lane, evidence, parent}``; ``issue`` is the
    worktree's. ``lane`` is
    ``{session_pid, repo, issue}`` for a process inside an agent session.
    ``cwd_of(pid)`` returns a session's working directory, or ``None``."""
    by_pid = {row["pid"]: row for row in rows}
    own = {pid: _own(row) for pid, row in by_pid.items()}
    session_folder: Dict[int, Optional[str]] = {}
    out: Dict[int, Dict[str, Any]] = {}
    for pid, row in by_pid.items():
        pids, end = _chain(row, by_pid, own)
        sessions = [p for p in pids if own[p].session]
        session = sessions[-1] if sessions else None
        # Above the session sits whatever launched it, which is not what the lane works on.
        inside = pids[: pids.index(session) + 1] if session is not None else pids
        folder = next((own[p].folder for p in inside if own[p].folder), None)
        if session is not None and folder is None:
            if session not in session_folder:
                session_folder[session] = fleet_folder((cwd_of(session) or "") + "/")
            folder = session_folder[session]
        repo, issue = split_worktree(folder) if folder else (None, None)
        if session is not None or folder:
            owner_class = FLEET
            evidence = "own path" if own[pid].folder else "agent session" if session is not None else "parent chain"
        elif end == "top" and all(own[p].readable for p in pids):
            owner_class, evidence = NON_FLEET, "parent chain"
        else:
            owner_class, evidence = UNKNOWN, None
        out[pid] = {
            "class": owner_class, "app": own[pid].app, "repo": repo, "issue": issue, "evidence": evidence,
            "parent": _parent(row, by_pid)[0],
            "lane": {"session_pid": session, "repo": repo, "issue": issue} if session is not None else None,
        }
    return out
