"""Recover Docker or WSL: the engine, one container, a prune, one distribution, all of WSL.

Each action has a ``plan`` that names what it takes down from a fresh reading, and
a ``perform`` whose outcome comes from another reading taken afterwards. A hung
engine or a hung WSL is what these exist for, so a state that cannot be read does
not refuse them: the plan says what could not be named.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional

from src import services
from src.concurrency.pools import ACTION, run_on
from src.diagnostics import ownership
from src.health.actions import protection
from src.health.actions.errors import ActionRefused
from src.health.actions.plan import CONFIRMED, FAILED, NOT_CONFIRMED, Outcome, Plan
from src.health.probes import docker_wsl
from src.health.probes.docker_disk import DISTRO
from src.health.probes.docker_wsl import RUNNING, STOPPED, UNKNOWN, Reply

_COMMAND_S = 120.0
_PRUNE_S = 600.0
_SIZE = re.compile(r"^\s*([\d.]+)\s*([kMGT]?)B")
_FACTOR = {"": 1, "k": 10 ** 3, "M": 10 ** 6, "G": 10 ** 9, "T": 10 ** 12}
_RECLAIMABLE = re.compile(r"^Reclaimable:\s*(.+)$", re.MULTILINE)
_STOPPED_FILTERS = ["--filter", "status=exited", "--filter", "status=created", "--filter", "status=dead"]


def _read() -> Dict[str, Any]:
    return docker_wsl.read()


def _command(argv: List[str], timeout_s: float = _COMMAND_S) -> Reply:
    return docker_wsl.run_command(argv, timeout_s)


async def _state() -> Dict[str, Any]:
    return await run_on(ACTION, _read)


def _present(section: Dict[str, Any], what: str) -> None:
    if section["state"] in (docker_wsl.NOT_INSTALLED, docker_wsl.UNSUPPORTED):
        raise ActionRefused("not-available", f"Refused: {what} is not available on this machine")


def _running_containers(docker: Dict[str, Any]) -> List[str]:
    """The containers that stop with the engine, by name; says so when they could not be listed."""
    if docker["state"] == STOPPED:
        return []
    if docker["containers"] is None:
        return ["every running container (they could not be listed)"]
    return [f"container {c['name']}" for c in docker["containers"] if c["state"] == RUNNING]


def _docker_down(docker: Dict[str, Any]) -> List[str]:
    return [] if docker["state"] in (STOPPED, docker_wsl.NOT_INSTALLED) else ["the Docker engine", *_running_containers(docker)]


def parse_bytes(text: str) -> Optional[int]:
    """A size as Docker prints it (``179MB``, ``12kB (virtual 1GB)``) in bytes."""
    match = _SIZE.match(text)
    return round(float(match[1]) * _FACTOR[match[2]]) if match else None


def _shown(size: Optional[int]) -> str:
    return "size not read" if size is None else f"{size / 10 ** 6:,.1f} MB"


# ------------------------------------------------------------------ WSL


def _inside(distro: str) -> Optional[List[str]]:
    """The programs running in ``distro``, or ``None`` when it does not answer. Blocking."""
    reply = _command(["wsl.exe", "-d", distro, "-e", "ps", "-eo", "comm="], 10.0)
    return None if reply.problem else sorted({line.strip() for line in reply.out.splitlines() if line.strip()})


async def _distro_notes(distros: List[str]) -> List[str]:
    """What runs in each distribution; refuses when one holds an agent session or remote access."""
    notes = []
    for name in distros:
        programs = await run_on(ACTION, _inside, name)
        if programs is None:
            notes.append(f"What runs inside {name} could not be read")
            continue
        kept = next((p for p in programs if protection.is_kept_program(p)), None)
        if kept is not None:
            raise ActionRefused(protection.SESSION if ownership.is_session({"name": kept}) else protection.REMOTE_ACCESS,
                                f"Refused: {kept} runs inside {name}, and agent sessions and remote access are never stopped")
        notes.append(f"Running inside {name}: {', '.join(programs)}")
    return notes


async def plan_wsl_terminate(target: Dict[str, Any]) -> Plan:
    wsl = (await _state())["wsl"]
    _present(wsl, "WSL")
    if target["distro"] == DISTRO:
        raise ActionRefused(protection.DOCKER_WSL, "Refused: that distribution is the Docker engine; use the Docker restart")
    if wsl["distros"] is None:
        raise ActionRefused("not-readable", f"Refused: the distributions could not be listed ({wsl['reason']}). "
                                            "A WSL shutdown does not need the list")
    distro = next((d for d in wsl["distros"] if d["name"] == target["distro"]), None)
    if distro is None:
        raise ActionRefused("not-found", "Refused: there is no WSL distribution of that name", 404)
    if distro["state"] == STOPPED:
        raise ActionRefused("not-running", "Refused: that distribution is already stopped")
    return Plan([f"WSL distribution {distro['name']} and everything running in it"],
                await _distro_notes([distro["name"]]), key=[distro["name"]])


async def perform_wsl_terminate(target: Dict[str, Any], _plan: Plan) -> Outcome:
    reply = await run_on(ACTION, _command, ["wsl.exe", "--terminate", target["distro"]])
    wsl = (await _state())["wsl"]
    found = next((d["state"] for d in wsl["distros"] or [] if d["name"] == target["distro"]), UNKNOWN)
    if found == STOPPED:
        return Outcome(CONFIRMED, "The distribution is stopped")
    if reply.problem:
        return Outcome(FAILED if found == RUNNING else NOT_CONFIRMED, reply.problem)
    return Outcome(NOT_CONFIRMED, f"The distribution's state afterwards is {found}")


async def plan_wsl_shutdown(_target: Dict[str, Any]) -> Plan:
    state = await _state()
    wsl, docker = state["wsl"], state["docker"]
    _present(wsl, "WSL")
    if wsl["distros"] is None:
        down, notes, names = ["every WSL distribution (they could not be listed)"], [], []
    else:
        names = [d["name"] for d in wsl["distros"] if d["state"] != STOPPED]
        if not names and wsl["vm"]["state"] == STOPPED:
            raise ActionRefused("not-running", "Refused: WSL is already stopped")
        down = [f"WSL distribution {name} and everything running in it" for name in names if name != DISTRO]
        notes = await _distro_notes([name for name in names if name != DISTRO])
    down += _docker_down(docker)
    return Plan(down or ["the WSL virtual machine"], notes, key=[sorted(names), sorted(_docker_down(docker))])


async def perform_wsl_shutdown(_target: Dict[str, Any], _plan: Plan) -> Outcome:
    reply = await run_on(ACTION, _command, ["wsl.exe", "--shutdown"])
    wsl = (await _state())["wsl"]
    if wsl["state"] == STOPPED:
        return Outcome(CONFIRMED, "Every WSL distribution is stopped")
    if reply.problem:
        return Outcome(NOT_CONFIRMED, reply.problem)
    up = [d["name"] for d in wsl["distros"] or [] if d["state"] != STOPPED]
    return Outcome(NOT_CONFIRMED, f"Not stopped afterwards: {', '.join(up)}" if up else "WSL could not be read afterwards")


# --------------------------------------------------------------- Docker


async def plan_docker_restart(_target: Dict[str, Any]) -> Plan:
    docker = (await _state())["docker"]
    _present(docker, "Docker")
    if docker["state"] == STOPPED:
        raise ActionRefused("not-running", "Refused: the Docker engine is stopped; start it from the Hub tab")
    down = _docker_down(docker)
    return Plan(down, ["A container comes back only if its restart policy says so"], key=sorted(down))


async def perform_docker_restart(_target: Dict[str, Any], plan: Plan) -> Outcome:
    done = await services.restart_docker_desktop()
    docker = (await _state())["docker"]
    steps = "; ".join(f"{s['name']}: {s['detail']}" for s in done["steps"])
    if docker["state"] != RUNNING:
        return Outcome(NOT_CONFIRMED, f"The engine is not confirmed running afterwards ({steps})")
    if not done["ok"]:
        return Outcome(FAILED, f"The engine was not restarted ({steps})")
    up = _docker_down(docker)
    missing = [name for name in plan.takes_down if name.startswith("container ") and name not in up]
    detail = "The engine stopped and runs again"
    return Outcome(CONFIRMED, f"{detail}; not running yet: {', '.join(missing)}" if missing else detail,
                   {"not_running_yet": missing})


def _started_at(container_id: str) -> Optional[str]:
    reply = _command(["docker", "inspect", "--format", "{{.State.StartedAt}}", container_id], 10.0)
    return None if reply.problem else reply.out.strip() or None


def _find(docker: Dict[str, Any], name: str) -> Optional[Dict[str, Any]]:
    return next((c for c in docker["containers"] or [] if name in (c["name"], c["id"])), None)


async def plan_container_restart(target: Dict[str, Any]) -> Plan:
    docker = (await _state())["docker"]
    _present(docker, "Docker")
    if docker["containers"] is None:
        raise ActionRefused("not-readable", f"Refused: the containers could not be listed ({docker['reason'] or 'the engine is stopped'})")
    found = _find(docker, target["container"])
    if found is None:
        raise ActionRefused("not-found", "Refused: there is no container of that name", 404)
    return Plan([f"container {found['name']}"], [f"It is {found['state']} now"], key=[found["id"]],
                readings={"id": found["id"]})


async def perform_container_restart(_target: Dict[str, Any], plan: Plan) -> Outcome:
    container = plan.readings["id"]
    before = await run_on(ACTION, _started_at, container)
    reply = await run_on(ACTION, _command, ["docker", "restart", container])
    after = await run_on(ACTION, _started_at, container)
    found = _find((await _state())["docker"], container)
    if reply.problem:
        return Outcome(FAILED if before is not None and after == before else NOT_CONFIRMED, reply.problem)
    if before is None or after is None or before == after or found is None or found["state"] != RUNNING:
        return Outcome(NOT_CONFIRMED, "The container is not confirmed running with a new start time")
    return Outcome(CONFIRMED, "The container runs again with a new start time")


# ---------------------------------------------------------------- prune


def _unused(run: Callable[[List[str]], Reply]) -> Dict[str, Any]:
    """The stopped containers, dangling images and build cache a prune removes. Blocking.

    ``docker system df`` would answer all three, but it also measures every volume,
    which takes minutes on a slow disk."""
    stopped = docker_wsl.json_rows(run(["docker", "ps", "--all", "--size", *_STOPPED_FILTERS, "--format", "{{json .}}"]))
    images = docker_wsl.json_rows(run(["docker", "images", "--filter", "dangling=true", "--format", "{{json .}}"]))
    cache = run(["docker", "buildx", "du"])
    total = _RECLAIMABLE.search(cache.out) if cache.problem is None else None
    return {
        "containers": None if stopped is None else [
            {"id": r.get("ID"), "name": r.get("Names"), "bytes": parse_bytes(str(r.get("Size", "")))} for r in stopped],
        "images": None if images is None else [
            {"id": r.get("ID"), "bytes": parse_bytes(str(r.get("Size", "")))} for r in images],
        "build_cache_bytes": parse_bytes(total[1]) if total else None,
    }


def _bytes(unused: Dict[str, Any]) -> Optional[int]:
    """Everything together, or ``None`` when any part of it was not read."""
    if unused["containers"] is None or unused["images"] is None:
        return None
    sizes = [unused["build_cache_bytes"], *(row["bytes"] for row in unused["containers"] + unused["images"])]
    return None if any(size is None for size in sizes) else sum(sizes)


async def plan_docker_prune(_target: Dict[str, Any]) -> Plan:
    docker = (await _state())["docker"]
    _present(docker, "Docker")
    if docker["state"] != RUNNING:
        raise ActionRefused("not-running", "Refused: a prune needs a Docker engine that answers")
    unused = await run_on(ACTION, _unused, _command)
    if unused["containers"] is None or unused["images"] is None:
        raise ActionRefused("not-readable", "Refused: what a prune would remove could not be listed")
    down = [f"stopped container {c['name']} ({_shown(c['bytes'])})" for c in unused["containers"]]
    down += [f"dangling image {i['id']} ({_shown(i['bytes'])})" for i in unused["images"]]
    if unused["build_cache_bytes"] != 0:
        down.append(f"unused build cache (up to {_shown(unused['build_cache_bytes'])})")
    if not down:
        raise ActionRefused("nothing-to-do", "Refused: there is nothing to prune")
    total = _bytes(unused)
    return Plan(down, [f"Frees up to {_shown(total)}", "Volumes are never removed"],
                key=sorted(str(row["id"]) for row in unused["containers"] + unused["images"]),
                readings={"frees_up_to_bytes": total})


async def perform_docker_prune(_target: Dict[str, Any], plan: Plan) -> Outcome:
    problems = []
    for what in ("container", "image", "builder"):
        reply = await run_on(ACTION, _command, ["docker", what, "prune", "--force"], _PRUNE_S)
        if reply.problem:
            problems.append(reply.problem)
    left = await run_on(ACTION, _unused, _command)
    before, after = plan.readings["frees_up_to_bytes"], _bytes(left)
    freed = max(0, before - after) if before is not None and after is not None else None
    readings = {"freed_bytes": freed}
    if left["containers"] is None or left["images"] is None:
        return Outcome(NOT_CONFIRMED, "; ".join([*problems, "What is left could not be listed"]), readings)
    remaining = set(plan.key) & {str(row["id"]) for row in left["containers"] + left["images"]}
    if remaining or problems:
        return Outcome(NOT_CONFIRMED, "; ".join([*problems, f"{len(remaining)} of {len(plan.key)} listed items are left"]), readings)
    return Outcome(CONFIRMED, f"Everything listed is gone, {_shown(freed)} freed", readings)
