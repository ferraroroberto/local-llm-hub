"""What the fleet's own marker files say about running lanes and gates.

Two files under the shared hooks-state folder, both written by the fleet's
tooling and only read here:

* ``active-issues.json``: which issue each agent session works on, by the
  session's own pid;
* ``gate-inflight/<pid>.json``: one per running gate, with its checkout and, when
  the gate publishes it, the current ``stage``.

A machine without them has lanes with no issue and no stages, never wrong ones.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from src.diagnostics.attribution import fleet_folder
from src.diagnostics.ownership import split_worktree

logger = logging.getLogger(__name__)

STATE_DIR_ENV = "CLAUDE_HOOKS_STATE_DIR"
STAGE_UNKNOWN = "stage unknown"
# The markers hold whole seconds and are written after the process they name started.
_STAMP_SLACK_S = 2.0


@dataclass(frozen=True)
class Claim:
    repo: str
    issue: int
    since: float


@dataclass(frozen=True)
class Gate:
    repo: Optional[str]
    issue: Optional[int]
    stage: str
    since: float


@dataclass(frozen=True)
class Markers:
    claims: Dict[int, Claim] = field(default_factory=dict)  # by the session's pid
    gates: Dict[int, Gate] = field(default_factory=dict)  # by the gate's pid


def names(marker_since: float, process_started: float) -> bool:
    """Whether a marker can be about this process: one that started after it only reuses the pid."""
    return process_started <= marker_since + _STAMP_SLACK_S


def state_dir() -> Path:
    override = os.environ.get(STATE_DIR_ENV)
    return Path(override) if override else Path.home() / ".claude" / "hooks" / "state"


def _epoch(text: Any) -> float:
    return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()


def _claims(body: Any) -> Dict[int, Claim]:
    out: Dict[int, Claim] = {}
    for row in body.values() if isinstance(body, dict) else ():
        try:
            pid = int(row["owner_pid"])
            claim = Claim(str(row["repo"]).lower(), int(row["number"]), _epoch(row["started_at"]))
        except (KeyError, TypeError, ValueError):
            continue  # a row without an owner names no session
        if pid not in out or claim.since > out[pid].since:
            out[pid] = claim
    return out


def _gate(body: Any) -> Tuple[int, Gate]:
    folder = fleet_folder(str(body["repo"]) + "/")
    repo, issue = split_worktree(folder) if folder else (None, None)
    return int(body["pid"]), Gate(repo, issue, str(body.get("stage") or STAGE_UNKNOWN), _epoch(body["started"]))


class MarkerReader:
    """Reads the markers each sample; the issue file only when it changed."""

    def __init__(self, folder: Optional[Path] = None) -> None:
        self._folder = folder
        self._stamp: Optional[Tuple[int, int]] = None
        self._claims: Dict[int, Claim] = {}

    def read(self) -> Markers:
        folder = self._folder or state_dir()
        return Markers(self._read_claims(folder / "active-issues.json"), self._read_gates(folder / "gate-inflight"))

    def _read_claims(self, path: Path) -> Dict[int, Claim]:
        try:
            stat = path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
            if stamp != self._stamp:
                self._claims = _claims(json.loads(path.read_text(encoding="utf-8")))
                self._stamp = stamp
        except FileNotFoundError:
            self._stamp, self._claims = None, {}
        except (OSError, ValueError) as exc:
            # Mid-replace on Windows: the last good reading stands until the next sample.
            logger.debug("lane markers: active issues not read: %s", exc)
        return self._claims

    @staticmethod
    def _read_gates(folder: Path) -> Dict[int, Gate]:
        out: Dict[int, Gate] = {}
        try:
            entries = list(folder.glob("*.json"))
        except OSError:
            return out
        for entry in entries:
            try:
                pid, gate = _gate(json.loads(entry.read_text(encoding="utf-8")))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                logger.debug("lane markers: gate marker not read: %s", exc)
                continue
            out[pid] = gate
        return out
