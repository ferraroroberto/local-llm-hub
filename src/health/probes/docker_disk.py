"""Docker Desktop's WSL data disk: its size on the host against a cap.

Docker Desktop keeps every image, container and volume in one dynamic VHDX
(``docker_data.vhdx``). The file grows as Docker writes and never returns the
blocks it frees, so it can sit hundreds of GB above what the disk holds inside.
This watch reads the file's size on the host and the virtual disk size from
the VHDX's own metadata, both from the file, so the judgement needs neither
Docker nor WSL to answer. The file is judged against the cap:
``docker_disk.cap_gb`` when set, else the virtual size, which is the most the
file can grow to. A size it cannot read is ``unknown``, never fine. While the
``docker-desktop`` distro runs it also reads the ext4 use inside the disk, to
say how much a compaction would return; that read is best-effort and only
ever adds detail.

Sizes are in GB of 2**30 bytes, the unit Windows Explorer shows the file in.

It is read-only: it never compacts, trims, prunes or resizes anything. The
fix it names is the owner's compaction recipe in docs/operations/telemetry-langfuse.md.
"""

from __future__ import annotations

import logging
import os
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.health import settings
from src.health.core import periodic
from src.no_window import NO_WINDOW

logger = logging.getLogger(__name__)

DISTRO = "docker-desktop"
MOUNT = "/mnt/docker-desktop-disk"
_GB = 1 << 30
# VHDX layout (MS-VHDX): the region table sits at 192 KiB; its metadata region
# lists items by GUID, one of which is the 8-byte virtual disk size.
_REGION_TABLE_OFFSET = 0x30000
_METADATA_REGION = uuid.UUID("8B7CA206-4790-4B9A-B8FE-575F050F886E")
_VIRTUAL_DISK_SIZE = uuid.UUID("2FA54224-CD1B-4876-B211-5DBED83BF4B8")
_WSL_TIMEOUT_S = 20
FIX = ("Compact the Docker data disk with the owner recipe in docs/operations/telemetry-langfuse.md "
       "(Compacting the Docker data disk)")

# argv -> stdout, or ``None`` when the command could not run or failed.
Runner = Callable[[List[str]], Optional[str]]


def _run_wsl(args: List[str]) -> Optional[str]:
    """Run ``wsl.exe`` with UTF-8 output; ``None`` (logged) when it fails or times out."""
    env = {**os.environ, "WSL_UTF8": "1"}
    try:
        # stdin closed: wsl.exe otherwise waits on an inherited console input.
        result = subprocess.run(["wsl.exe", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=_WSL_TIMEOUT_S, env=env,
                                creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.info("ℹ️ docker disk watch: wsl.exe %s did not run: %s", " ".join(args), exc)
        return None
    if result.returncode != 0:
        logger.info("ℹ️ docker disk watch: wsl.exe %s exited %s", " ".join(args), result.returncode)
        return None
    return result.stdout


def default_vhdx_path() -> Optional[Path]:
    local = os.environ.get("LOCALAPPDATA")
    return Path(local) / "Docker" / "wsl" / "disk" / "docker_data.vhdx" if local else None


def read_virtual_size(vhdx: Path) -> Optional[int]:
    """The VHDX's virtual disk size in bytes from its metadata, ``None`` (logged) when unreadable.

    Readable while WSL has the disk attached: the file is opened shared, read-only."""
    try:
        with vhdx.open("rb") as f:
            if f.read(8) != b"vhdxfile":
                logger.info("ℹ️ docker disk watch: %s is not a VHDX", vhdx)
                return None
            f.seek(_REGION_TABLE_OFFSET)
            table = f.read(64 * 1024)
            if table[:4] != b"regi":
                return None
            for i in range(struct.unpack_from("<I", table, 8)[0]):
                guid, offset, length, _required = struct.unpack_from("<16sQII", table, 16 + 32 * i)
                if uuid.UUID(bytes_le=guid) != _METADATA_REGION:
                    continue
                f.seek(offset)
                meta = f.read(length)
                if meta[:8] != b"metadata":
                    return None
                for j in range(struct.unpack_from("<H", meta, 10)[0]):
                    item, item_offset, _len = struct.unpack_from("<16sII", meta, 32 + 32 * j)
                    if uuid.UUID(bytes_le=item) == _VIRTUAL_DISK_SIZE:
                        return int(struct.unpack_from("<Q", meta, item_offset)[0])
    except (OSError, struct.error) as exc:
        logger.info("ℹ️ docker disk watch: virtual size of %s not readable: %s", vhdx, exc)
    return None


def parse_running(stdout: str) -> bool:
    """Whether ``wsl -l --running -q`` lists the Docker distro."""
    names = {line.strip().strip("\x00") for line in stdout.splitlines()}
    return DISTRO in names


def parse_df(stdout: str) -> Optional[Tuple[int, int]]:
    """``(size_bytes, used_bytes)`` from ``df -B1 -P <mount>``, ``None`` when unreadable."""
    for line in reversed(stdout.strip().splitlines()):
        parts = line.split()
        if len(parts) >= 6 and parts[-1] == MOUNT:
            try:
                return int(parts[1]), int(parts[2])
            except ValueError:
                return None
    return None


def take_sample(vhdx: Optional[Path], run: Runner = _run_wsl) -> Dict[str, Any]:
    """One reading: the file's size and virtual size, and the use inside when the distro runs.

    ``inside_state`` is ``ok``, ``unreadable`` (the distro runs but the read did not
    answer) or ``not_running`` (Docker is off, so the distro is not woken just
    to measure it)."""
    out: Dict[str, Any] = {"ts": time.time(), "path": str(vhdx) if vhdx else None, "file_bytes": None,
                           "virtual_bytes": None, "used_bytes": None, "inside_state": "unreadable"}
    if vhdx is not None:
        try:
            out["file_bytes"] = vhdx.stat().st_size
        except OSError as exc:
            logger.info("ℹ️ docker disk watch: %s not readable: %s", vhdx, exc)
        else:
            out["virtual_bytes"] = read_virtual_size(vhdx)
    running = run(["-l", "--running", "-q"])
    if running is not None and not parse_running(running):
        out["inside_state"] = "not_running"
    elif running is not None:
        df = run(["-d", DISTRO, "-e", "df", "-B1", "-P", MOUNT])
        sizes = parse_df(df) if df is not None else None
        if sizes is not None:
            out["used_bytes"], out["inside_state"] = sizes[1], "ok"
    return out


def _gb(value: Optional[float]) -> str:
    return "unknown" if value is None else f"{value / _GB:,.0f} GB"


def judge(sample: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    """The finding and the payload block for one sample."""
    cap_gb = cfg.get("cap_gb")
    cap_bytes = float(cap_gb) * _GB if cap_gb else sample["virtual_bytes"]
    file_bytes = sample["file_bytes"]
    percent = round(100.0 * file_bytes / cap_bytes, 1) if file_bytes is not None and cap_bytes else None
    used = sample["used_bytes"]
    block = {"path": sample["path"], "file_gb": _round_gb(file_bytes), "cap_gb": _round_gb(cap_bytes),
             "cap_source": "config" if cap_gb else ("virtual_size" if cap_bytes else None),
             "virtual_gb": _round_gb(sample["virtual_bytes"]), "used_gb": _round_gb(used), "percent_of_cap": percent,
             "reclaimable_gb": _round_gb(file_bytes - used) if file_bytes is not None and used is not None else None,
             "inside_state": sample["inside_state"],
             "sampled_at": sample["ts"]}
    if file_bytes is None:
        level, reason = "unknown", f"Docker data disk size not readable ({sample['path'] or 'LOCALAPPDATA not set'})"
    elif percent is None:
        level, reason = "unknown", (f"Docker data disk is {_gb(file_bytes)} but its virtual size is not "
                                    "readable: set docker_disk.cap_gb")
    else:
        inside = (f"; {_gb(used)} used inside" if used is not None
                  else "; use inside not read (Docker is off)" if sample["inside_state"] == "not_running"
                  else "; use inside not read (the WSL read failed)")
        reason = f"Docker data disk {_gb(file_bytes)} on the host, {percent:g}% of its {_gb(cap_bytes)} cap{inside}"
        level = ("act" if percent >= float(cfg["act_percent"])
                 else "watch" if percent >= float(cfg["watch_percent"]) else "ok")
    finding = None if level == "ok" else {
        "level": level, "kind": "disk", "metric": "docker_disk_percent", "value": percent,
        "process": None, "reason": reason, "fix": FIX if level != "unknown" else None}
    return {"level": level, "reason": reason, "finding": finding, "block": block}


def _round_gb(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value / _GB, 1)


class DockerDiskWatch:
    """The latest judgement for the machine verdict. Thread-safe: the loop
    thread writes, request handlers read."""

    def __init__(self, run: Runner = _run_wsl,
                 vhdx_of: Optional[Callable[[Dict[str, Any]], Optional[Path]]] = None) -> None:
        self._lock = threading.Lock()
        self._run = run
        self._vhdx_of = vhdx_of or _vhdx_from_cfg
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._latest: Optional[Dict[str, Any]] = None
            self._cfg: Dict[str, Any] = settings.DEFAULTS["docker_disk"]

    def tick(self, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Read and judge once. Blocking: run it in a thread."""
        cfg = (cfg or settings.load())["docker_disk"]
        out = judge(take_sample(self._vhdx_of(cfg), self._run), cfg)
        if out["level"] in ("watch", "act"):
            logger.warning("⚠️ docker disk watch: %s: %s. Suggested: %s", out["level"], out["reason"], FIX)
        with self._lock:
            self._latest, self._cfg = out, cfg
        return out

    def health_block(self, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Findings and the ``docker_disk`` block for the machine verdict.

        ``None`` when the watch is off, has not read yet, or this machine has no
        Docker Desktop data folder. A reading older than the stale limit is an
        ``unknown`` finding, so an unmeasured disk never reads as a small one."""
        now = time.time() if now is None else now
        with self._lock:
            latest, cfg = self._latest, self._cfg
        if latest is None or not cfg.get("enabled", True):
            return None
        age = now - latest["block"]["sampled_at"]
        if age > float(cfg["interval_s"]) * float(cfg["stale_after_intervals"]):
            stale = {"level": "unknown", "kind": "disk", "metric": "docker_disk_percent", "value": None,
                     "process": None, "reason": f"Docker data disk not read for {age / 3600:.0f} h", "fix": None}
            return {"findings": [stale], "block": latest["block"]}
        return {"findings": [latest["finding"]] if latest["finding"] else [], "block": latest["block"]}


def _vhdx_from_cfg(cfg: Dict[str, Any]) -> Optional[Path]:
    configured = cfg.get("vhdx_path")
    return Path(os.path.expandvars(configured)) if configured else default_vhdx_path()


def applies(cfg: Dict[str, Any]) -> bool:
    """Whether this machine has a Docker Desktop WSL data folder to watch."""
    if sys.platform != "win32":
        return False
    vhdx = _vhdx_from_cfg(cfg)
    # The Docker folder two levels up exists on any machine with Docker Desktop
    # installed, even before the disk file is first created.
    return vhdx is not None and vhdx.parent.parent.parent.exists()


WATCH = DockerDiskWatch()


async def run_loop() -> None:
    """Read forever on the configured cadence; never raises out of a tick."""

    def _log(out: Dict[str, Any], first: bool) -> None:
        (logger.info if first else logger.debug)("ℹ️ docker disk watch: %s (%s)", out["level"], out["reason"])

    cfg = settings.load()["docker_disk"]
    if cfg.get("enabled", True) and not applies(cfg):
        logger.info("ℹ️ docker disk watch: no Docker Desktop WSL data folder on this machine")
        return
    await periodic.run_periodic(
        "docker disk watch", load_cfg=settings.load, tick=WATCH.tick,
        interval_of=lambda c: c["docker_disk"]["interval_s"], floor_s=60.0,
        enabled_of=lambda c: c["docker_disk"].get("enabled", True),
        boot_delay_of=lambda c: c["docker_disk"]["boot_delay_s"], disabled_in="config/health_watch.json",
        on_result=_log)
