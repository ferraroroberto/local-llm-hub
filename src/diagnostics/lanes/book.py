"""Who owns each running process, established once and kept for its lifetime.

:func:`src.diagnostics.ownership.resolve` is the one lookup; this keeps what it
needs between samples. An owner is resolved when a process is first seen,
because that is when its parents are most likely still running: a shell that
starts a tool and exits would otherwise leave the tool without an owner. For the
same reason a parent that has exited stays readable for a short while.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from src.diagnostics import ownership
from src.diagnostics.lanes import jobs

Key = Tuple[int, float]  # pid and start time: Windows reuses pids
Identify = Callable[[int, float], Tuple[Optional[str], Optional[List[str]]]]

# How long an exited process still answers for a child first seen after it.
_EXITED_KEEP_S = 60.0


@dataclass(frozen=True)
class Known:
    """One process: its owner and the processes above it, itself first."""

    owner: Dict[str, Any]
    chain: Tuple[Key, ...]
    session: Optional[Key]
    by_executor: bool  # it is, or runs under, the launcher's process that runs one Job


class ProcessBook:
    """Not thread-safe: one sampler thread owns it."""

    def __init__(self, identify: Identify, cwd_of: ownership.CwdOf) -> None:
        self._identify, self._read_cwd = identify, cwd_of
        self._rows: Dict[Key, Dict[str, Any]] = {}
        self._by_pid: Dict[int, List[Key]] = {}
        self._last_seen: Dict[Key, float] = {}
        self._cwd: Dict[Key, Optional[str]] = {}
        self.known: Dict[Key, Known] = {}

    def update(self, rows: Sequence[Dict[str, Any]], now: float) -> None:
        """Take one reading of the process table; ``now`` is any steady clock."""
        fresh: List[Key] = []
        for row in rows:
            key = (row["pid"], row["started_at"])
            self._last_seen[key] = now
            if key in self._rows:
                continue
            exe, args = self._identify(*key)
            self._rows[key] = {"pid": row["pid"], "ppid": row["ppid"], "name": row["name"],
                               "started_at": row["started_at"], "exe": exe,
                               "cmdline": " ".join(args) if args else None}
            self._by_pid.setdefault(row["pid"], []).append(key)
            fresh.append(key)
        # Every new row is in first, so a parent listed after its child is still found.
        for key in fresh:
            self.known[key] = self._know(key)
        self._forget(now)

    def _chain(self, key: Key) -> Tuple[Key, ...]:
        chain = [key]
        while True:
            row = self._rows[chain[-1]]
            # The latest holder of the parent's pid that is not younger than the child.
            held = [k for k in self._by_pid.get(row["ppid"], ()) if k[1] <= row["started_at"] and k not in chain]
            if not held:
                return tuple(chain)
            chain.append(max(held, key=lambda k: k[1]))

    def _know(self, key: Key) -> Known:
        chain = self._chain(key)
        by_pid = {pid: (pid, started) for pid, started in chain}

        def cwd_of(pid: int) -> Optional[str]:
            session = by_pid[pid]
            if session not in self._cwd:
                self._cwd[session] = self._read_cwd(pid)
            return self._cwd[session]

        owner = ownership.resolve([self._rows[k] for k in chain], cwd_of)[key[0]]
        lane = owner["lane"]
        return Known(owner=owner, chain=chain, session=by_pid[lane["session_pid"]] if lane else None,
                     by_executor=any(jobs.is_executor(self._rows[k]) for k in chain))

    def _forget(self, now: float) -> None:
        gone = [key for key, seen in self._last_seen.items() if now - seen > _EXITED_KEEP_S]
        for key in gone:
            for table in (self._rows, self._last_seen, self._cwd, self.known):
                table.pop(key, None)
            left = [k for k in self._by_pid[key[0]] if k != key]
            if left:
                self._by_pid[key[0]] = left
            else:
                del self._by_pid[key[0]]
