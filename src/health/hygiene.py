"""What a log and temp cleanup would remove, from ``config/hygiene.json``. Report only.

Each declared task names a folder inside a fleet repo and an age or size bound.
This module lists directories and reads file sizes and times; it has no code that
deletes, moves or truncates, because every task that should delete needs its own
owner decision.

A task that points outside the fleet folders is rejected when the config loads
and is never walked. A folder that could not be read in full is ``unknown`` and
gives no numbers, so a blind spot never reads as "nothing to clean".
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Dict, List, Optional, Tuple

from ..atomic_write import read_json
from ..concurrency.hot_snapshot import HotSnapshot
from ..concurrency.pools import HEAVY_READ, run_on
from ..diagnostics.storage import is_dir_link
from ..fleet_paths import fleet_root

logger = logging.getLogger(__name__)

DEFAULT_PATH = Path(__file__).resolve().parents[2] / "config" / "hygiene.json"

# One task's walk stops here and reads "unknown": a folder this large needs a narrower task.
MAX_ENTRIES = 200_000
WALK_BUDGET_S = 30.0

_BOUNDS = ("max_age_days", "max_total_mb")


@dataclass(frozen=True)
class Task:
    """One declared task. ``rejected`` and ``unread`` say why ``path`` is not walked."""

    id: str
    folder: str
    max_age_days: Optional[float] = None
    max_total_mb: Optional[float] = None
    path: Optional[str] = None
    rejected: str = ""
    unread: str = ""


class _Rejected(Exception):
    """A declaration that must not be walked."""


class _Unreadable(Exception):
    """A folder that could not be read in full."""


def _os_reason(exc: OSError) -> str:
    """The error without the path it carries."""
    return f"{type(exc).__name__}: {exc.strerror or 'could not be read'}"


def _bound(raw: Dict[str, Any], key: str) -> Optional[float]:
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        raise _Rejected(f"{key} must be a number above 0")
    return float(value)


def _inside_fleet(folder: str, root: Path) -> str:
    """The real path of ``folder`` under ``root``, refused when it is not a folder inside a fleet repo."""
    if PurePosixPath(folder).anchor or PureWindowsPath(folder).anchor:
        raise _Rejected("folder must be relative to the fleet root")
    parts = PureWindowsPath(folder).parts
    if ".." in parts or len(parts) < 2:
        raise _Rejected("folder must be <repo>/<folder> under the fleet root, without '..'")
    # realpath follows every symlink and junction, so a link leading outside shows where it really goes.
    real_root = os.path.realpath(root)
    real = os.path.realpath(os.path.join(real_root, *parts))
    try:
        inside = Path(os.path.normcase(real)).relative_to(os.path.normcase(real_root))
    except ValueError as exc:
        raise _Rejected("folder leads outside the fleet folders") from exc
    if len(inside.parts) < 2:
        raise _Rejected("folder leads to a whole repo or to the fleet root")
    return real


def _task(raw: Any, index: int, root: Optional[Path], root_reason: str) -> Task:
    if not isinstance(raw, dict):
        return Task(id=f"task {index + 1}", folder="", rejected="a task must be an object")
    task_id = str(raw.get("id") or f"task {index + 1}")
    folder = raw.get("folder")
    folder = folder if isinstance(folder, str) else ""
    try:
        extra = sorted(k for k in raw if k not in ("id", "folder", *_BOUNDS) and not k.startswith("_"))
        if extra:
            raise _Rejected(f"unknown key {extra[0]!r}")
        if not raw.get("id") or not folder:
            raise _Rejected("a task needs an id and a folder")
        age, size = (_bound(raw, key) for key in _BOUNDS)
        if age is None and size is None:
            raise _Rejected("a task needs max_age_days or max_total_mb")
        if root is None:
            return Task(task_id, folder, age, size, unread=f"fleet root unknown: {root_reason}")
        return Task(task_id, folder, age, size, path=_inside_fleet(folder, root))
    except _Rejected as exc:
        return Task(task_id, folder, rejected=str(exc))
    except (OSError, ValueError) as exc:
        reason = _os_reason(exc) if isinstance(exc, OSError) else str(exc)
        return Task(task_id, folder, unread=reason)


def load_tasks(path: Optional[Path] = None) -> Optional[List[Task]]:
    """The declared tasks, each checked against the fleet folders; ``None`` when the config cannot be read."""
    data = read_json(path or DEFAULT_PATH, "hygiene config")
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        return None
    root = fleet_root()
    tasks = [_task(raw, i, root.path, root.reason) for i, raw in enumerate(data["tasks"])]
    for task in tasks:
        if task.rejected:
            logger.warning("⚠️ hygiene task %s rejected: %s", task.id, task.rejected)
    return tasks


def _files(top: str) -> List[Tuple[float, int]]:
    """``(mtime, bytes)`` of every file under ``top``. Links are not followed. Raises rather than return a part."""
    end = time.monotonic() + WALK_BUDGET_S
    files: List[Tuple[float, int]] = []
    stack = [top]
    entries = 0
    while stack:
        with os.scandir(stack.pop()) as it:
            for entry in it:
                entries += 1
                if entries > MAX_ENTRIES:
                    raise _Unreadable(f"more than {MAX_ENTRIES} entries")
                if time.monotonic() >= end:
                    raise _Unreadable(f"not read within {WALK_BUDGET_S:.0f} s")
                if entry.is_dir(follow_symlinks=False):
                    if not is_dir_link(entry):
                        stack.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    # os.stat, not entry.stat: Windows' listing lags on a file still being written.
                    info = os.stat(entry.path, follow_symlinks=False)
                    files.append((info.st_mtime, info.st_size))
    return files


def _past(files: List[Tuple[float, int]], task: Task, now: float) -> Tuple[int, int]:
    """Files and bytes past the bound: older than the age, or beyond the size cap counting newest first."""
    cutoff = None if task.max_age_days is None else now - task.max_age_days * 86400
    cap = None if task.max_total_mb is None else task.max_total_mb * 1024 * 1024
    count = past_bytes = running = 0
    for mtime, size in sorted(files, reverse=True):
        running += size
        if (cutoff is not None and mtime < cutoff) or (cap is not None and running > cap):
            count += 1
            past_bytes += size
    return count, past_bytes


def _bound_text(task: Task) -> str:
    bounds = []
    if task.max_age_days is not None:
        bounds.append(f"{task.max_age_days:g} days")
    if task.max_total_mb is not None:
        bounds.append(f"{task.max_total_mb:g} MB in total")
    return " or ".join(bounds)


def _row(task: Task, now: float) -> Dict[str, Any]:
    state, reason, count, size = "ok", None, None, None
    if task.rejected:
        state, reason = "rejected", task.rejected
    elif task.unread:
        state, reason = "unknown", task.unread
    else:
        try:
            count, size = _past(_files(task.path), task, now)
        except _Unreadable as exc:
            state, reason = "unknown", str(exc)
        except FileNotFoundError:
            state, reason = "unknown", "the folder, or a file in it, does not exist"
        except OSError as exc:
            state, reason = "unknown", _os_reason(exc)
    if state == "ok":
        line = f"{task.id}: {count} files, {size / 1024 / 1024:.1f} MB past {_bound_text(task)}"
    else:
        line = f"{task.id}: {state} ({reason})"
    return {"id": task.id, "folder": task.folder, "max_age_days": task.max_age_days,
            "max_total_mb": task.max_total_mb, "state": state, "reason": reason,
            "files": count, "bytes": size, "line": line}


def report(path: Optional[Path] = None, *, now: Optional[float] = None) -> Dict[str, Any]:
    """One row per declared task. ``state`` is ``ok`` only when every task was read."""
    now = time.time() if now is None else now
    tasks = load_tasks(path)
    if tasks is None:
        return {"state": "unknown", "reason": "the hygiene config could not be read",
                "sampled_at": now, "tasks": None}
    rows = [_row(task, now) for task in tasks]
    unread = sum(row["state"] != "ok" for row in rows)
    return {"state": "unknown" if unread else "ok",
            "reason": f"{unread} of {len(rows)} tasks not read" if unread else None,
            "sampled_at": now, "tasks": rows}


async def _build() -> Dict[str, Any]:
    return await run_on(HEAVY_READ, report)


SNAPSHOT: HotSnapshot[Dict[str, Any]] = HotSnapshot("hygiene", _build, refresh_after_s=60.0, max_age_s=600.0)
