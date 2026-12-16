"""Drop dead temp-folder entries from the Gemini project list AgentsView reads.

AgentsView resolves every folder named in Gemini's ``projects.json`` on each
discovery pass. For a folder that no longer exists it scans all siblings under
the nearest existing parent; under a temp directory holding very many
subfolders that is tens of seconds of CPU per entry, repeated on every poll.
A temp folder that is gone never comes back, so its entry is safe to drop.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import List

from src.atomic_write import atomic_write_text, read_json

logger = logging.getLogger(__name__)


def _projects_file() -> Path:
    """``projects.json`` under ``GEMINI_DIR`` (AgentsView's override) or ``~/.gemini``."""
    root = os.environ.get("GEMINI_DIR", "").strip()
    return (Path(root) if root else Path.home() / ".gemini") / "projects.json"


def _canonical(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _is_dead_temp_folder(path: str, temp_prefix: str) -> bool:
    if not _canonical(path).startswith(temp_prefix):
        return False
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        # Existence unknown: keep the entry.
        return False
    return False


def prune_dead_temp_projects() -> List[str]:
    """Remove entries for vanished temp folders; return the removed paths.

    Soft-fails: a missing, malformed or unwritable file is left as it is.
    """
    target = _projects_file()
    data = read_json(target, "Gemini project list")
    projects = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(projects, dict):
        return []
    temp_prefix = os.path.join(_canonical(tempfile.gettempdir()), "")
    dead = [p for p in projects if _is_dead_temp_folder(p, temp_prefix)]
    if not dead:
        return []
    for path in dead:
        del projects[path]
    try:
        atomic_write_text(target, json.dumps(data, indent=2, ensure_ascii=False))
    except OSError as exc:
        logger.warning("⚠️ gemini projects: could not rewrite %s: %s", target, exc)
        return []
    logger.info(
        "🧹 gemini projects: removed %d dead temp folder(s) from %s: %s",
        len(dead), target, ", ".join(dead),
    )
    return dead
