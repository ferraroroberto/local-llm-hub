"""Docker's and WSL's own health: the engine, each container, each distribution, the VM's memory.

Read when asked, never on a loop, and never in a way that starts anything.
``wsl.exe -l`` only lists. Asking the Docker CLI about an engine whose
distribution is stopped could wake it, so the CLI is called only while WSL says
the ``docker-desktop`` distribution runs; when that cannot be established,
Docker is ``unknown`` and is not asked.

States: ``running``; ``stopped``; ``not_installed``; ``unsupported`` (not
Windows); ``unknown`` for a read that failed or timed out, never folded into
one of the others.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, NamedTuple, Optional

from src.concurrency.hot_snapshot import HotSnapshot
from src.concurrency.pools import HEAVY_READ, run_on
from src.health.probes import win_probe
from src.health.probes.docker_disk import DISTRO
from src.no_window import NO_WINDOW

logger = logging.getLogger(__name__)

RUNNING, STOPPED, NOT_INSTALLED = "running", "stopped", "not_installed"
UNSUPPORTED, UNKNOWN = "unsupported", "unknown"
_TIMEOUT_S = 10
_VM_PROCESS = "vmmemwsl"
_NO_DISTROS = "WSL_E_DEFAULT_DISTRO_NOT_FOUND"
_UNITS_MB = {"B": 1 / 1024 ** 2, "KIB": 1 / 1024, "MIB": 1.0, "GIB": 1024.0, "TIB": 1024.0 ** 2}
_SIZE = re.compile(r"^\s*([\d.]+)\s*([KMGT]?i?B)\s*$", re.IGNORECASE)
_HEALTH = re.compile(r"\((?:health: )?(healthy|unhealthy|starting)\)")


class Reply(NamedTuple):
    """One command's answer. ``problem`` says why there is none; ``missing`` that the program is absent."""

    out: str = ""
    problem: Optional[str] = None
    missing: bool = False


Run = Callable[[List[str]], Reply]


def run_command(argv: List[str], timeout_s: float = _TIMEOUT_S) -> Reply:
    """Run one Docker or WSL command, without a window and with a time limit. Blocking."""
    label = " ".join(argv[:2])
    exe = shutil.which(argv[0])
    if exe is None:
        return Reply(problem=f"{argv[0]} is not on PATH", missing=True)
    try:
        done = subprocess.run([exe, *argv[1:]], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout_s,
                              env={**os.environ, "WSL_UTF8": "1"}, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        return Reply(problem=f"{label} did not answer in {timeout_s:g} s")
    except OSError as exc:
        return Reply(problem=f"{label} did not start: {type(exc).__name__}")
    if done.returncode != 0:
        # The output can name paths, so it stays in the log.
        logger.info("ℹ️ docker and WSL health: %s exited %s: %s", label, done.returncode,
                    (done.stderr or done.stdout).strip()[:300])
        return Reply(out=done.stdout + done.stderr, problem=f"{label} failed with exit code {done.returncode}")
    return Reply(out=done.stdout)


def parse_distros(stdout: str) -> Optional[List[Dict[str, Any]]]:
    """The rows of ``wsl -l -v``, or ``None`` when the output is not that table.

    A state word this does not know (a translated Windows, a new WSL) is ``unknown``."""
    lines = [line for line in stdout.replace("\x00", "").splitlines() if line.strip()]
    rows = []
    for line in lines[1:]:
        parts = line.replace("*", " ", 1).split()
        if len(parts) < 3 or not parts[-1].isdecimal():
            return None
        word = parts[-2].lower()
        rows.append({"name": " ".join(parts[:-2]), "state": word if word in (RUNNING, STOPPED) else UNKNOWN,
                     "version": int(parts[-1]), "default": line.lstrip().startswith("*")})
    return rows or None


def _vm_memory_mb() -> Optional[float]:
    """The WSL virtual machine's memory, or ``None`` when it is not running. Raises ``OSError``."""
    sizes = [int(r["private_bytes"]) for r in win_probe.process_table() if str(r["name"]).lower() == _VM_PROCESS]
    return round(sum(sizes) / 1024 ** 2, 1) if sizes else None


def _vm(distros: Optional[List[Dict[str, Any]]], vm_memory_mb: Callable[[], Optional[float]]) -> Dict[str, Any]:
    try:
        memory = vm_memory_mb()
    except OSError as exc:
        return {"state": UNKNOWN, "reason": f"the process table could not be read: {type(exc).__name__}",
                "memory_mb": None}
    if memory is not None:
        return {"state": RUNNING, "reason": None, "memory_mb": memory}
    # Only a version 2 distribution runs in the virtual machine.
    if distros is None or any(d["version"] != 1 and d["state"] != STOPPED for d in distros):
        return {"state": UNKNOWN, "reason": "no virtual machine process was found, and WSL is not known to be stopped",
                "memory_mb": None}
    return {"state": STOPPED, "reason": None, "memory_mb": None}


def read_wsl(run: Run, vm_memory_mb: Callable[[], Optional[float]]) -> Dict[str, Any]:
    """Each distribution's state and the virtual machine's memory."""
    reply = run(["wsl.exe", "-l", "-v"])
    if reply.missing:
        return {"state": NOT_INSTALLED, "reason": None, "distros": [],
                "vm": {"state": NOT_INSTALLED, "reason": None, "memory_mb": None}}
    distros: Optional[List[Dict[str, Any]]] = None
    problem = reply.problem
    if problem is None:
        distros = parse_distros(reply.out)
        problem = None if distros is not None else "wsl.exe -l answered in a form that could not be read"
    elif _NO_DISTROS in reply.out:
        distros, problem = [], None
    vm = _vm(distros, vm_memory_mb)
    if distros is None:
        return {"state": UNKNOWN, "reason": problem, "distros": None, "vm": vm}
    states = {d["state"] for d in distros}
    if RUNNING in states:
        state, reason = RUNNING, None
    elif UNKNOWN in states:
        state, reason = UNKNOWN, "a distribution's state could not be read"
    else:
        state, reason = STOPPED, None
    return {"state": state, "reason": reason, "distros": distros, "vm": vm}


def json_rows(reply: Reply) -> Optional[List[Dict[str, Any]]]:
    """One JSON object per line, ``None`` when there is no answer or a line is not one."""
    if reply.problem is not None:
        return None
    try:
        rows = [json.loads(line) for line in reply.out.splitlines() if line.strip()]
    except ValueError:
        return None
    return rows if all(isinstance(r, dict) for r in rows) else None


def _size_mb(text: str) -> Optional[float]:
    match = _SIZE.match(text)
    unit = _UNITS_MB.get(match[2].upper()) if match else None
    return round(float(match[1]) * unit, 1) if match and unit else None


def _percent(text: Any) -> Optional[float]:
    try:
        return float(str(text).rstrip("% "))
    except ValueError:
        return None


def _resources(row: Dict[str, Any]) -> Dict[str, Any]:
    """CPU (percent of one core, as Docker counts it) and memory of one container."""
    used, _, limit = str(row.get("MemUsage", "")).partition("/")
    out = {"cpu_percent": _percent(row.get("CPUPerc")), "memory_mb": _size_mb(used), "memory_limit_mb": _size_mb(limit)}
    read = out["cpu_percent"] is not None and out["memory_mb"] is not None
    return {"state": "ok" if read else UNKNOWN, **out}


def _container(row: Dict[str, Any], stats: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    state = str(row.get("State") or UNKNOWN).lower()
    health = _HEALTH.search(str(row.get("Status", "")))
    return {"id": row.get("ID"), "name": row.get("Names"), "state": state, "health": health[1] if health else None,
            # Only a running container uses any; for the rest "none" is a fact, not a failed read.
            "resources": _resources(stats.get(str(row.get("ID")), {})) if state == RUNNING else None}


def _docker(state: str, reason: Optional[str] = None,
            containers: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    return {"state": state, "reason": reason, "containers": containers}


def read_docker(run: Run, wsl: Dict[str, Any]) -> Dict[str, Any]:
    """The engine and its containers, given what WSL said about Docker's distribution."""
    if wsl["distros"] is None:
        return _docker(UNKNOWN, "whether Docker's WSL distribution runs could not be read, so Docker was not asked")
    distro = next((d for d in wsl["distros"] if d["name"] == DISTRO), None)
    if distro is None:
        if shutil.which("docker") is None:
            return _docker(NOT_INSTALLED)
        return _docker(UNKNOWN, "Docker has no WSL distribution here, so asking it could start it")
    if distro["state"] == STOPPED:
        return _docker(STOPPED)
    if distro["state"] != RUNNING:
        return _docker(UNKNOWN, "the state of Docker's WSL distribution could not be read, so Docker was not asked")
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="docker-health") as pool:
        listed = pool.submit(run, ["docker", "ps", "--all", "--format", "{{json .}}"])
        measured = pool.submit(run, ["docker", "stats", "--no-stream", "--format", "{{json .}}"])
        ps, stats = listed.result(), measured.result()
    rows, usage = json_rows(ps), json_rows(stats)
    unreadable = "answered in a form that could not be read"
    if rows is None:
        return _docker(UNKNOWN, ps.problem or f"docker ps {unreadable}")
    reason = None if usage is not None else f"container resources not read: {stats.problem or f'docker stats {unreadable}'}"
    return _docker(RUNNING, reason, [_container(row, {str(r.get("ID")): r for r in usage or []}) for row in rows])


def read(run: Run = run_command, vm_memory_mb: Callable[[], Optional[float]] = _vm_memory_mb) -> Dict[str, Any]:
    """Both readings, once. Blocking: run it in a worker thread."""
    started = time.perf_counter()
    if sys.platform == "win32":
        wsl = read_wsl(run, vm_memory_mb)
        docker = read_docker(run, wsl)
    else:
        reason = "read on Windows only"
        wsl = {"state": UNSUPPORTED, "reason": reason, "distros": None,
               "vm": {"state": UNSUPPORTED, "reason": reason, "memory_mb": None}}
        docker = _docker(UNSUPPORTED, reason)
    return {"sampled_at": time.time(), "sample_ms": round((time.perf_counter() - started) * 1000, 1),
            "docker": docker, "wsl": wsl}


async def _build() -> Dict[str, Any]:
    return await run_on(HEAVY_READ, read)


SNAPSHOT: "HotSnapshot[Dict[str, Any]]" = HotSnapshot(
    "docker and WSL health", _build, refresh_after_s=15.0, max_age_s=60.0)
