"""Per-run temp root for the test suite: every test file lands inside it, and it must end empty.

``tests/conftest.py`` points ``TEMP``/``TMP``/``TMPDIR`` and ``tempfile.tempdir`` at one
short directory under the system temp folder, so anything a test (or a server it spawns)
creates there is attributable to this run and can be removed with it, while a parallel
lane's folders in the shared temp folder are never touched or counted.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
import time
from pathlib import Path

log = logging.getLogger(__name__)

# Tool singletons that live in the temp folder by design and go away with the root;
# they are not test leaks. Anything else directly under the root is a leak.
# ``playwright-pytest-`` is pytest-playwright's artifacts folder: its newer releases delete it at
# config cleanup, after ``pytest_sessionfinish`` runs the leak check, so it is still present then.
TOOL_CACHE_PREFIXES: tuple[str, ...] = (
    "pytest-of-",
    "node-compile-cache",
    "semgrep-mcp",
    "torchinductor_",
    "playwright-pytest-",
)

_REMOVE_ATTEMPTS = 6


def _make_writable_and_retry(func, path, _exc_info) -> None:
    """``rmtree`` error hook: git object files and SQLite files are read-only on Windows."""
    os.chmod(path, stat.S_IWRITE)
    func(path)


def close_log_files_under(root: Path) -> None:
    """Close every logging file handler writing under ``root``: Windows cannot delete an open file."""
    prefix = str(root.resolve()).lower()
    loggers = [logging.getLogger(), *(lg for lg in logging.root.manager.loggerDict.values() if isinstance(lg, logging.Logger))]
    for logger in loggers:
        for handler in list(logger.handlers):
            target = getattr(handler, "baseFilename", None)
            if target and str(target).lower().startswith(prefix):
                logger.removeHandler(handler)
                handler.close()


def remove_tree(path: Path) -> bool:
    """Remove ``path``, retrying while a child process still holds a handle; ``True`` when gone."""
    close_log_files_under(path)
    for attempt in range(1, _REMOVE_ATTEMPTS + 1):
        if not path.exists():
            return True
        try:
            shutil.rmtree(path, onerror=_make_writable_and_retry)
        except OSError as exc:
            log.warning("⚠️ temp removal attempt %d/%d of %s failed: %s", attempt, _REMOVE_ATTEMPTS, path, exc)
            time.sleep(0.25 * attempt)
    return not path.exists()


def leftovers(root: Path, owned: tuple[str, ...] = ()) -> list[str]:
    """Names directly under ``root`` that are neither a tool cache nor one of ``owned``."""
    return sorted(
        child.name
        for child in root.iterdir()
        if child.name not in owned and not child.name.startswith(TOOL_CACHE_PREFIXES)
    )
