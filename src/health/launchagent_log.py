"""Bound the log launchd writes for the Mac hub.

launchd owns ``data/logs/launchagent.log`` (the plist's ``StandardOutPath`` and
``StandardErrorPath``), opens it in append mode and hands the hub the
descriptor, so renaming it would leave the hub writing to the renamed file.
Trimming it in place does work: the next append lands at the new end. A host
with no such file (anything but a Mac run by launchd) is left alone.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from .core.periodic import run_ticks

logger = logging.getLogger(__name__)

LOG_PATH = Path(__file__).resolve().parents[2] / "data" / "logs" / "launchagent.log"

# The same 8 MB the tray's server.log and its three older files can hold. Half is
# kept on a trim, so a burst leaves history behind it and trims stay rare.
MAX_BYTES = 8_000_000
KEEP_BYTES = 4_000_000
CHECK_INTERVAL_S = 60.0


def trim(path: Path = LOG_PATH, max_bytes: int = MAX_BYTES, keep_bytes: int = KEEP_BYTES) -> bool:
    """Cut ``path`` down to its newest ``keep_bytes`` once it exceeds ``max_bytes``."""
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return False
    if size <= max_bytes:
        return False
    # runtime-write-exempt: the log under data/logs that the LaunchAgent plist names
    with path.open("r+b") as handle:
        handle.seek(-keep_bytes, os.SEEK_END)
        tail = handle.read()
        _, newline, whole_lines = tail.partition(b"\n")
        handle.seek(0)
        handle.write(whole_lines if newline else tail)
        handle.truncate()
    logger.info("ℹ️ %s trimmed from %d bytes to its newest %d", path.name, size, keep_bytes)
    return True


async def run_loop() -> None:
    """Check the size for as long as the hub runs, starting at once."""
    await run_ticks(
        "launchagent log", None,
        load_cfg=lambda: None,
        tick=lambda _cfg: trim(),
        interval_of=lambda _cfg: CHECK_INTERVAL_S,
        floor_s=CHECK_INTERVAL_S,
        fail_label="trim",
    )
