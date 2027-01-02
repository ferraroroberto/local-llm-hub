"""Launch the e2e test hub cut off from this machine's live services (#592).

``tests/e2e/conftest.py`` runs this as ``python -m tests.e2e._isolated_hub``
in place of a bare ``uvicorn src.server:app``. A bare hub is the production
app with production config: every admin page load probed the live hub on
``:8000`` and whisper on ``:8090``, spawned ``claude`` / ``agy`` /
``nvidia-smi`` / ``llama-server`` / ``whisper-server`` / ``docker``, and its
Machines / placement endpoints SSH'd and TCP-probed the real LAN peers. So a
run's result depended on those services, and it loaded them.

Two layers, both installed before ``src.server`` is imported:

* **Isolation** (:func:`isolate_from_live_services`) — the hub reads the
  pinned committed config with no ``machines.local.yaml`` beside it (so no
  peer has an address to dial), starts none of its background control loops,
  and gets a fixed install report and inert GPU / Docker / LAN-IP / backend
  probes.
* **Egress guard** (:func:`install_egress_guard`) — an audit hook that
  refuses, and records, every socket connect or send to anything but a
  loopback socket this process bound itself (its listener, the event loop's
  self-pipe) and every process spawn but ``git``. The hook fires
  before the OS call, so a regressed isolation stub is refused rather than
  reaching a live service; ``conftest.py`` fails the test that caused it.
  :func:`_prove_guard_armed` refuses a canary of each kind at boot, so a
  guard that silently stopped firing cannot pass as a quiet run.

The hub runs on ``src.event_loop``'s selector loop, as ``src.server.main()``
does: every TCP connect then goes through ``socket.connect``, which is what
the audit hook sees.
"""

from __future__ import annotations

import argparse
import asyncio
import errno
import json
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
import weakref
from pathlib import Path
from typing import Any, List, Optional

from src.runtime_data import app_dir_env_var

# Spawned for build identity (``/admin/api/version``'s git sha and config
# sha). Local and read-only — not a service. ``npx`` runs the pinned esbuild that bundles the
# admin's ES modules (app_web/js_bundle.py): it reaches no hub service, only the npm cache.
ALLOWED_EXECUTABLES = frozenset({"git", "npx"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
VIOLATIONS_FILE = "egress-violations.jsonl"

_CANARY_LAN = ("192.0.2.1", 9)  # TEST-NET-1: reserved, never routed
_CANARY_LOOPBACK = ("127.0.0.1", 9)  # discard port — nothing of ours binds it
_CANARY_EXECUTABLE = "e2e-egress-guard-canary"

_guard_lock = threading.Lock()
_guard_state = threading.local()


def _project_frames() -> List[str]:
    """The innermost repo frames of the refused call — enough to name the
    code path in a failure message. Empty for a connect made inside an
    anyio connect subtask (async httpx) — the target address still names it."""
    frames = []
    for fr in traceback.extract_stack()[:-3]:
        path = fr.filename.replace("\\", "/")
        for root in ("/src/", "/app_web/"):
            if root in path:
                frames.append(f"{root.strip('/')}/{path.split(root, 1)[1]}:{fr.lineno} {fr.name}")
    return frames[-6:]


def _executable_name(executable: Any, args: Any) -> str:
    """``git`` for ``git``, a ``.../git.EXE`` path or ``"git log"``; a quoted path
    with spaces (``"C:/Program Files/nodejs/npx.CMD" --yes``) is read up to its
    closing quote. An unterminated quote yields a mangled name, refused, which
    fails closed."""
    if executable is not None:
        target = os.fsdecode(executable)
    elif isinstance(args, (str, bytes)):
        text = os.fsdecode(args).lstrip()
        target = text[1:].split('"', 1)[0] if text.startswith('"') else text.split(" ", 1)[0]
    else:
        target = os.fsdecode(list(args)[0]) if args else ""
    return Path(target.strip('"')).stem.lower()


def install_egress_guard(violations_path: Path) -> None:
    """Refuse and record every egress but to this process's own loopback
    sockets, and every spawn but ``ALLOWED_EXECUTABLES``."""
    # Loopback sockets this process bound: the hub's listener, and the
    # listener half of the selector loop's self-pipe ``socketpair()``.
    own_sockets: "weakref.WeakSet[socket.socket]" = weakref.WeakSet()

    def refuse(kind: str, target: str, exc: OSError) -> None:
        if not getattr(_guard_state, "canary", False):
            record = {"kind": kind, "target": target, "stack": _project_frames()}
            with _guard_lock, violations_path.open("a", encoding="utf-8") as fp:
                fp.write(json.dumps(record) + "\n")
        raise exc

    def own_port(port: Any) -> bool:
        for sock in list(own_sockets):
            try:
                if sock.getsockname()[1] == port:
                    return True
            except OSError:  # closed since
                continue
        return False

    def allowed(address: Any) -> bool:
        return (
            isinstance(address, tuple)
            and len(address) >= 2
            and str(address[0]).lower() in LOOPBACK_HOSTS
            and own_port(address[1])
        )

    def hook(event: str, args: tuple) -> None:
        # Writing the record opens a file, which is itself an audit event.
        if getattr(_guard_state, "busy", False):
            return
        _guard_state.busy = True
        try:
            if event == "socket.bind":
                sock, address = args
                if isinstance(address, tuple) and str(address[0]).lower() in LOOPBACK_HOSTS:
                    own_sockets.add(sock)
            elif event in ("socket.connect", "socket.sendto"):
                address = args[1]
                if not allowed(address):
                    refuse(
                        event, repr(address),
                        ConnectionRefusedError(
                            errno.ECONNREFUSED,
                            f"e2e egress guard refused {event} to {address!r} (#592)",
                        ),
                    )
            elif event == "subprocess.Popen":
                name = _executable_name(args[0], args[1])
                if name not in ALLOWED_EXECUTABLES:
                    refuse(
                        event, name,
                        PermissionError(errno.EACCES, f"e2e egress guard refused spawning {name!r} (#592)"),
                    )
            elif event in ("os.system", "os.startfile", "os.spawn", "os.exec", "os.posix_spawn"):
                refuse(
                    event, repr(args)[:200],
                    PermissionError(errno.EACCES, f"e2e egress guard refused {event} (#592)"),
                )
        finally:
            _guard_state.busy = False

    sys.addaudithook(hook)


def _prove_guard_armed() -> None:
    """Refuse a LAN connect, a loopback connect to a port this process does
    not own, and a spawn — on purpose, unrecorded. Exits the process if any
    gets through to the OS; ``conftest.py`` then fails the boot with this
    message instead of running an unguarded suite."""
    _guard_state.canary = True
    try:
        for label, attempt, refusal in (
            ("LAN connect", lambda: socket.create_connection(_CANARY_LAN, timeout=0.1), ConnectionRefusedError),
            ("loopback connect", lambda: socket.create_connection(_CANARY_LOOPBACK, timeout=0.1), ConnectionRefusedError),
            # no-window-exempt: the egress guard must refuse this spawn before any process exists
            ("spawn", lambda: subprocess.Popen([_CANARY_EXECUTABLE]), PermissionError),
        ):
            try:
                attempt()
            except refusal as exc:
                if "e2e egress guard" in str(exc):
                    continue
                raise SystemExit(f"e2e egress guard is not armed: canary {label} failed on its own: {exc!r}")
            except OSError as exc:
                raise SystemExit(f"e2e egress guard is not armed: canary {label} reached the OS: {exc!r}")
            raise SystemExit(f"e2e egress guard is not armed: canary {label} succeeded")
    finally:
        _guard_state.canary = False


def _pin_config(state_dir: Path) -> None:
    """Point the hub at the pinned committed config, alone in ``state_dir``.

    Same copy the unit suite reads (``tests/conftest.py``, #565): placement
    edits on ``main`` cannot change it, and with no identity overlay beside it
    no peer host has an address, so nothing can dial the LAN. Must run before
    any module that binds ``CONFIG_PATH`` at import (``src.config_write``).
    """
    from src import host_profile
    from tests._placement_fixture import committed_config_path, pin_placement_text

    pinned = state_dir / "models.yaml"
    pinned.write_text(
        pin_placement_text(committed_config_path().read_text(encoding="utf-8")),
        encoding="utf-8",
    )
    host_profile.CONFIG_PATH = pinned
    host_profile._CONFIG_CACHE.clear()


def _stub(module: Any, name: str, replacement: Any) -> None:
    """``setattr`` that fails the boot if the target was renamed away — a
    stub that silently patched nothing would only surface as guard refusals."""
    if not hasattr(module, name):
        raise SystemExit(f"e2e isolation: {module.__name__}.{name} no longer exists")
    setattr(module, name, replacement)


def _isolate_usage_data(state_dir: Path) -> None:
    """Point every Code Usage source at an empty path under ``state_dir``.

    The summary endpoint otherwise cold-scans this machine's whole Claude /
    Codex / Copilot session history (about 40 s on a ~300k-record history,
    over half the suite's wall time), folds it into ``data/`` snapshots and
    renders it, so a run's result and duration depended on whoever's history
    was on the box. The tab's assertions are about structure, which an empty
    history exercises just as well; the parsers, vendor filter and response
    shape are unit-tested (tests/routers/test_code_usage_router.py, #599).
    """
    from src.usage import (
        claude_code_otel,
        code_usage,
        code_usage_history,
        codex_usage,
        copilot_usage,
        pi_usage,
    )
    from src.usage.sessions import refresh, store

    os.environ[store.DB_ENV] = str(state_dir / "sessions.sqlite3")
    os.environ[refresh.COPILOT_DB_ENV] = str(state_dir / "no-copilot.sqlite3")
    empty = state_dir / "usage-empty"
    empty.mkdir(parents=True, exist_ok=True)
    otel_dir = state_dir / "telemetry"
    _stub(code_usage, "_CLAUDE_PROJECTS_DIR", empty)
    _stub(codex_usage, "_CODEX_SESSIONS_DIR", empty)
    _stub(pi_usage, "_PI_SESSIONS_DIR", empty)
    _stub(copilot_usage, "_CLI_SESSION_STATE_DIR", empty)
    _stub(copilot_usage, "_VSCODE_WORKSPACE_STORAGE_DIR", empty)
    _stub(claude_code_otel, "_DATA_DIR", otel_dir)
    _stub(claude_code_otel, "_DATA_FILE", otel_dir / "claude_code_otel_usage.jsonl")
    code_usage_history._reset_for_tests(state_dir / "code_usage_history.json")


def isolate_from_live_services(state_dir: Path) -> None:
    """Make the hub's live-machine probes inert and deterministic.

    Patched on the defining modules before ``src.server`` imports the
    routers, so ``from src.x import y`` bindings pick up the stubs too.
    """
    # Langfuse (Docker, :3000) and AgentsView (:8080) are live local
    # services. An empty base URL disables AgentsView (as tests/conftest.py
    # does) and fails every Langfuse call before a socket opens; OTel export
    # targets Langfuse too. Set before ``src.server`` loads ``.env``, which
    # never overrides a variable already present.
    os.environ["AGENTSVIEW_BASE_URL"] = ""
    os.environ["LANGFUSE_HOST"] = ""
    os.environ["OTEL_SDK_DISABLED"] = "true"
    os.environ["LLM_HUB_DICTATION_HISTORY"] = "0"
    # The usage log (#777) writes to the e2e state dir, never the real store.
    os.environ["LLM_HUB_USAGE_DB_PATH"] = str(state_dir / "usage.sqlite3")
    # Every other runtime database (the diagnostics store the Machines tab
    # opens) resolves under the app's data directory, so point that at the
    # e2e state dir too: a per-file override covers only the file it names
    # (project-scaffolding#404, #832). A diagnostics-file override inherited
    # from the caller's shell would outrank the directory, so drop it.
    os.environ.pop("LLM_HUB_DIAGNOSTICS_DB_PATH", None)
    os.environ[app_dir_env_var("local-llm-hub")] = str(state_dir / "runtime-data")
    _pin_config(state_dir)
    _isolate_usage_data(state_dir)

    from src import install, server_lifecycle, services, system_stats
    from src.hub_log import HUB_LOG
    from src.hub_observability import OBS
    from src.process import backend_process, server_process

    async def wire_loops_only() -> None:
        # The real startup also adopts and autostarts backends, launches
        # Docker/Langfuse/AgentsView, and runs the fleet reconcile, model
        # failover, config-drift and idle-unload loops — every one of them
        # reaches live processes or peers. The SPA needs only the SSE loop
        # wiring and the stats ring.
        loop = asyncio.get_running_loop()
        OBS.attach_loop(loop)
        HUB_LOG.attach_loop(loop)
        server_lifecycle._BACKGROUND_TASKS.append(loop.create_task(server_lifecycle._resource_sampler()))

    fixed_report = install.Report(checks=[
        install.Check("e2e", "Install checks", "ok", "fixed report in the e2e test hub (#592)"),
    ])

    def run_all_checks(*, use_cache: bool = False) -> install.Report:
        return fixed_report

    def docker_info(timeout_s: float) -> dict:
        return {"running": False, "error": "docker probe disabled in the e2e test hub"}

    def no_lan_ip() -> Optional[str]:
        return None

    _stub(server_lifecycle, "wire_observatory_loop", wire_loops_only)
    _stub(install, "run_all_checks", run_all_checks)
    _stub(system_stats, "gpu_stats", lambda: [])
    _stub(server_process, "lan_ip", no_lan_ip)
    # Whose sockets are listening is a live-machine fact, and where psutil
    # cannot read them (macOS without root) the fallback spawns lsof, which the
    # egress guard refuses. No backend runs in the test hub, so none is listening.
    _stub(server_process, "snapshot_listening_pids", lambda: {})
    _stub(services, "_docker_info_sync", docker_info)
    _stub(backend_process, "is_reachable", lambda model, timeout=1.5: False)
    _stub(backend_process, "probe_health", lambda model, timeout=1.5: None)


# Invented request records for the design-review walk's synthetic instance
# (#736, scripts/design_review_synthetic.py): (model, path, status, latency ms,
# tokens in, tokens out, error detail). Never real traffic, never a payload.
_DEMO_REQUESTS = (
    ("demo-chat", "/v1/messages", 200, 840.0, 1200, 310, ""),
    ("demo-chat", "/v1/messages", 200, 1310.0, 2400, 520, ""),
    ("demo-small", "/v1/chat/completions", 200, 420.0, 300, 90, ""),
    ("demo-vision", "/v1/chat/completions", 200, 2900.0, 1800, 240, ""),
    ("demo-speech", "/v1/audio/transcriptions", 200, 650.0, 0, 0, ""),
    ("demo-chat", "/v1/messages", 504, 30000.0, 900, 0, "Backend timed out"),
    ("demo-small", "/v1/chat/completions", 200, 380.0, 250, 70, ""),
    ("demo-missing", "/v1/messages", 404, 3.0, 0, 0, "Unknown model"),
    ("demo-chat", "/v1/messages", 200, 990.0, 1500, 400, ""),
    ("demo-small", "/v1/chat/completions", 503, 12.0, 0, 0, "Backend not running"),
)


def seed_demo_activity() -> None:
    """Fill the request and error rings with invented records, so a walk of
    the synthetic instance sees populated lists without any live traffic."""
    from src.hub_observability import OBS, RequestRecord

    now = time.time()
    for i, (model, path, status, latency, tin, tout, err) in enumerate(_DEMO_REQUESTS):
        OBS.record_request(RequestRecord(
            ts=now - (len(_DEMO_REQUESTS) - i) * 37, path=path, model=model,
            backend="openai" if "chat/completions" in path else "claude",
            status=status, latency_ms=latency, in_tok=tin, out_tok=tout,
            client="127.0.0.1", error_detail=err,
            # An invented trace id, so the Activity row opens its trace sheet
            # (#738); the instance has no Langfuse, so the preview shows its
            # offline fallback.
            trace_id="%032x" % (0xdec0de00 + i),
        ))


def seed_demo_lanes() -> None:
    """Invented lanes for the Diagnostics dialog: this hub runs no sampler, so the tables would say "not known"."""
    from src.diagnostics.lanes import history, jobs, sampler

    def group(kind: str, key: str, repo: Optional[str] = None, issue: Optional[int] = None, stage: str = "") -> Any:
        return history.Group(kind, key, repo, issue, stage)

    mb = 1024 ** 2
    usage = {
        group("lane", "sample-app#77", "sample-app", 77): history.Usage(24.0, 3100, 40 * mb, 12 * mb, 31),
        group("lane", "sample-app#77", "sample-app", 77, "unit tests"): history.Usage(21.5, 2400, 31 * mb, 9 * mb, 19),
        group("lane", "sample-tasks#12", "sample-tasks", 12): history.Usage(3.2, 640, 6 * mb, mb, 9),
        group("lane", "sample-notes@4321-1", "sample-notes"): history.Usage(0.4, 410, 0, 0, 4),
        history.job_group("sample-nightly"): history.Usage(4.0, 900, 5 * mb, 2 * mb, 7),
        group("app", "chrome"): history.Usage(2.1, 1800, mb, mb, 24),
        group("other", "other"): history.Usage(0.9, 860, 0, 0, 28),
        group("unknown", "unknown"): history.Usage(0.3, 220, 0, 0, 6),
    }
    now = time.time()
    history.write([history.Tick(now - 5 * i, 5.0, 16, 36.0, usage) for i in range(240, 0, -1)], 30)
    # Dated ahead, so the one sample never goes stale while a page is being looked at.
    sampler.SAMPLER._latest = history.Tick(now + 86400, 5.0, 16, 36.0, usage, jobs.RunningJobs(jobs.OK, None))


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--seed-demo", action="store_true",
                        help="fill the request/error rings with invented records (design-review synthetic instance)")
    args = parser.parse_args(argv)

    install_egress_guard(args.state_dir / VIOLATIONS_FILE)
    _prove_guard_armed()
    isolate_from_live_services(args.state_dir)
    if args.seed_demo:
        seed_demo_activity()
        seed_demo_lanes()

    import uvicorn

    from src.event_loop import LOOP_FACTORY

    uvicorn.run(
        "src.server:app", host="127.0.0.1", port=args.port,
        log_level="warning", reload=False, loop=LOOP_FACTORY,
    )


if __name__ == "__main__":
    main()
