"""Per-model backend process manager.

Each enabled local model in the registry gets its own singleton process +
per-backend log file (``data/logs/backend-<id>.log``) here. Keyed by model
id ("qwen", "glm", "whisper"). Used by the admin SPA's Models tab, the
tray, and the per-model launcher scripts to start/stop individual backends
and tail their output without global-state entanglement. The log file is
written by the child (not a hub-owned pipe), so it stays readable across a
hub restart and an inherited backend never writes into a closed pipe.

Two engine families share this manager:
  - `llama-server` for chat/completion GGUF models (qwen, glm, gemma4*)
  - `whisper-server` for whisper.cpp ASR (OpenAI-compatible /v1/audio/*)
The shape differences (binary location, -m vs --model flag, health
endpoint) are absorbed in `build_command` and `is_reachable`.

Ownership semantics mirror :mod:`src.process.server_process` — see its module
docstring. ``start(model_id)`` adopts an already-reachable backend on
the model's port instead of spawning a duplicate; ``stop(model_id)``
only stops what we spawned. Use :func:`force_stop_external` to reclaim
a port held by someone else.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

from ..fsio.runtime_files import open_for_write
from ..host_profile import resolve as resolve_host
from ..http_client import get_sync_client
from ..model_registry import (
    SPAWNABLE_BACKENDS,
    Model,
    enabled_models,
    local_models,
)
from .process_supervisor import (
    STOP_KILL_TIMEOUT_S,
    STOP_TERMINATE_TIMEOUT_S,
    OutcomeKind,
    ProcessOutcome,
    ProcessSupervisor,
    SpawnSpec,
)
from .server_process import (
    WIN_NEW_GROUP,
    kill_pid,
    resolve_external_pid,
)
from .serving_state import LoadRecord, Observation, Serving, derive, latch_ready

PROJECT_ROOT = Path(__file__).resolve().parents[2]
VENDOR_LLAMA = PROJECT_ROOT / "vendor" / "llama.cpp"
VENDOR_WHISPER = PROJECT_ROOT / "vendor" / "whisper.cpp"
VENDOR_COMFYUI = PROJECT_ROOT / "vendor" / "comfyui"
LOG_DIR = PROJECT_ROOT / "data" / "logs"
# Tail size returned by ``log_lines`` — replaces the old 1000-line ring.
LOG_TAIL_LINES = 400
# "Is this backend/hub up" liveness-probe budget, seconds: short because a dead
# backend is the common case on a box that only runs a subset of the registry,
# so every adopt-check and reachability sweep would otherwise stall on it.
LIVENESS_PROBE_TIMEOUT_S = 0.4


def _log_path(model_id: str) -> Path:
    """Per-backend log file: ``data/logs/backend-<id>.log`` (child-owned)."""
    return LOG_DIR / f"backend-{model_id}.log"


def _roll_log(model_id: str) -> Path:
    """Roll the previous run's log to ``.log.1`` and return the fresh path.

    Bounds growth to two files per backend (current + one backup) without
    needing the hub to manage rotation mid-run: the child owns the fd, so
    we can only rotate at spawn time. Best-effort — a failed roll never
    blocks a launch.
    """
    path = _log_path(model_id)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        if path.exists():
            backup = path.with_suffix(".log.1")
            backup.unlink(missing_ok=True)
            path.replace(backup)
    except OSError:
        pass
    return path


def llama_server_binary() -> Path:
    name = "llama-server.exe" if sys.platform == "win32" else "llama-server"
    return VENDOR_LLAMA / name


def whisper_server_binary() -> Path:
    name = "whisper-server.exe" if sys.platform == "win32" else "whisper-server"
    return VENDOR_WHISPER / name


def comfyui_python() -> Path:
    """ComfyUI's own venv interpreter.

    ComfyUI is a Python app, not a prebuilt binary, and gets an isolated venv
    so its wide dependency pin set can't resolve into the hub's — see
    ``scripts/install_comfyui.py``.
    """
    if sys.platform == "win32":
        return VENDOR_COMFYUI / ".venv" / "Scripts" / "python.exe"
    return VENDOR_COMFYUI / ".venv" / "bin" / "python"


# Engines the hub hosts as ``python -m src.<module>`` rather than a prebuilt binary.
_PYTHON_HOSTED_ENGINES = frozenset({"tts-server", "parakeet-server"})


def _is_whisper(model: Model) -> bool:
    return model.engine == "whisper-server" or model.backend == "whisper"


def _is_comfyui(model: Model) -> bool:
    return model.engine == "comfyui-server" or model.backend == "comfyui"


def vendor_dir_for(model: Model) -> Path:
    if _is_comfyui(model):
        return VENDOR_COMFYUI
    return VENDOR_WHISPER if _is_whisper(model) else VENDOR_LLAMA


class _BackendState:
    def __init__(self) -> None:
        self.proc: Optional[subprocess.Popen] = None
        # PID of a backend the hub inherited at startup — a process the
        # hub didn't itself spawn but recognises as one of its model
        # binaries listening on the right port. ``stop`` taskkill's it
        # instead of calling ``proc.terminate``. Its stdout still lands in
        # the per-backend log file (the child owns that fd), so ``log_lines``
        # returns its tail across a hub restart — see ``_log_path``.
        self.inherited_pid: Optional[int] = None
        # The inherited process's create-time, read when it was adopted:
        # Windows reuses PIDs aggressively, so a matching PID alone doesn't
        # prove it is still the backend. ``None`` = unreadable at adoption.
        self.inherited_create_time: Optional[float] = None
        # The current spawn or inheritance of this backend, kept until the hub
        # stops it on purpose: a process that dies while this is set died on
        # its own, which is what lets ``serving`` report "failed" instead of
        # "stopped". ``None`` = never spawned, or stopped by the hub.
        self.load: Optional[LoadRecord] = None


_STATES: Dict[str, _BackendState] = {}

# Set true by the admin /admin/api/hub/restart endpoint just before it
# signals the hub to exit. The shutdown handler reads it and SKIPS tearing
# the backend children down, so they survive the restart and the respawned
# hub re-adopts them via ``inherit_running_backends`` (shown as "running").
# Without this, a restart kills the very survivors inheritance exists to
# reclaim. Process-local: the respawned hub starts with it false.
_restart_pending = False


def set_restart_pending(value: bool = True) -> None:
    """Mark (or clear) that a hub restart is in flight — see ``_restart_pending``."""
    global _restart_pending
    _restart_pending = bool(value)


def restart_pending() -> bool:
    """True while a hub restart is in flight and backends must be left alive."""
    return _restart_pending


def _state_for(model_id: str) -> _BackendState:
    state = _STATES.get(model_id)
    if state is None:
        state = _BackendState()
        _STATES[model_id] = state
    return state


def is_running(model_id: str) -> bool:
    state = _state_for(model_id)
    p = state.proc
    if p is not None and p.poll() is None:
        return True
    return _inherited_alive(state)


def repo_tie(pid_: int) -> Optional[bool]:
    """Is this process tied to this checkout?

    ``True`` when its exe, command line or cwd is inside the repo, ``False`` when
    none is, ``None`` when it cannot be read.

    Checks all three, not exe alone: a hub-spawned python shim (``tts_server``)
    resolves its exe to the *base* interpreter outside the repo (the venv
    redirector — one hub, two PIDs), but its command line names
    ``<repo>\\.venv\\Scripts\\python(w).exe -m src.tts_server``. The repo path
    must end at a separator, so a sibling worktree (``<repo>-wt-1``) is not ours.
    """
    try:
        import psutil

        proc = psutil.Process(pid_)
        probes = [proc.exe() or ""]
        for getter in (proc.cmdline, proc.cwd):
            try:
                value = getter()
                probes.extend(value if isinstance(value, list) else [value or ""])
            except Exception:  # noqa: BLE001 — per-probe best-effort
                pass
    except Exception:  # noqa: BLE001 — gone or refused
        return None
    root = str(PROJECT_ROOT).lower().replace("/", "\\")
    normalised = (str(p).lower().replace("/", "\\") for p in probes)
    return any(p == root or root + "\\" in p for p in normalised)


def inherited_foreign(model_id: str) -> bool:
    """True iff this model is alive via an inherited PID whose process has
    **no tie to this repo** (:func:`repo_tie`) — an external sibling's server on
    a mutex-shared port, adopted for control but never spawned by the hub. The
    canonical case: voice-transcriber's own ``whisper-server`` holding :8090
    on the hub PC — the hub can route to it, but the fleet summary must not
    claim the hub runs it. Best-effort: an unreadable process (access denied,
    racing exit) reads as not-foreign rather than guessing.
    """
    state = _state_for(model_id)
    if not (state.proc is None and _inherited_alive(state)):
        return False
    return repo_tie(state.inherited_pid) is False


def pid(model_id: str) -> Optional[int]:
    state = _state_for(model_id)
    p = state.proc
    if p is not None and p.poll() is None:
        return p.pid
    if _inherited_alive(state):
        return state.inherited_pid
    return None


def _inherited_alive(state: "_BackendState") -> bool:
    pid_ = state.inherited_pid
    if pid_ is None:
        return False
    try:
        import psutil

        if not psutil.pid_exists(pid_):
            state.inherited_pid = None
            return False
        proc = psutil.Process(pid_)
        # Verify it's still the same process — PID reuse on Windows is
        # aggressive; if the create-time has changed, our PID is stale and
        # ``stop`` would kill an unrelated process.
        recorded = state.inherited_create_time
        if recorded is not None and proc.create_time() != recorded:
            logging.getLogger(__name__).info(
                "ℹ️ Inherited PID %s was reused by another process; dropping it", pid_,
            )
            state.inherited_pid = None
            state.inherited_create_time = None
            return False
        # Only POSIX keeps an exited process as a zombie. Windows' status() can
        # answer running or stopped only, and walks the whole system process
        # table to do it (tens of ms, on the event loop, per liveness check).
        if sys.platform != "win32" and proc.status() in (
            psutil.STATUS_ZOMBIE,
            psutil.STATUS_DEAD,
        ):
            state.inherited_pid = None
            return False
        return True
    except Exception:  # noqa: BLE001
        state.inherited_pid = None
        return False


def holder_confirmed(model: Model, holder_pid: Optional[int]) -> Optional[bool]:
    """Is the process holding *model*'s port that model's server binary?

    ``True`` confirmed, ``False`` another program, ``None`` not established (no
    PID, the process is gone, or its exe is unreadable). A listener counts as
    the backend only once this is ``True``: an unrelated program on the port is
    neither adopted nor routed to as ours.
    """
    if holder_pid is None:
        return None
    try:
        import psutil

        proc = psutil.Process(holder_pid)
        exe = proc.exe()
        try:
            cmdline = list(proc.cmdline() or [])
        except (psutil.AccessDenied, OSError):
            cmdline = []
    except Exception:  # noqa: BLE001 — NoSuchProcess / AccessDenied / OSError all mean "unreadable"
        return None
    if not exe:
        return None
    return _looks_like_backend_binary(exe, model, cmdline)


def serving(
    model: Model,
    reachable: bool,
    listening: Optional[Dict[int, list]],
    now: Optional[float] = None,
) -> Serving:
    """The model's serving state — the one derivation every reader uses.

    ``reachable`` is the caller's probe of the backend (``is_reachable``);
    ``listening`` the port → PIDs snapshot (``snapshot_listening_pids``),
    ``None`` when that snapshot failed. See :mod:`src.process.serving_state`.
    """
    state = _state_for(model.id)
    alive = is_running(model.id)
    exit_code: Optional[int] = None
    holders = (listening or {}).get(model.port) if model.port else None
    if alive:
        pid_ = pid(model.id)
    else:
        pid_ = holders[0] if holders else None
        if state.proc is not None:
            exit_code = state.proc.poll()
    foreign = not alive and bool(holders)
    obs = Observation(
        alive=alive, reachable=bool(reachable),
        port_known=listening is not None or not model.port,
        port_foreign=foreign,
        exit_code=exit_code, pid=pid_,
        holder_confirmed=holder_confirmed(model, pid_) if foreign else None,
    )
    return derive(obs, state.load, time.monotonic() if now is None else now)


def mark_ready(model_id: str) -> None:
    """Latch that this model's current spawn answered its readiness probe."""
    load = _state_for(model_id).load
    if load is not None:
        latch_ready(load)


def is_reachable(model: Model, timeout: float = 1.5) -> bool:
    if not model.url:
        return False
    # NB: strip the literal "/v1" suffix, not a character set. `str.rstrip`
    # takes a set of chars, so `"...:8091/v1".rstrip("/v1")` eats the port's
    # trailing "1" too and yields ":809" — a dead port. removesuffix is exact.
    base = model.url.removesuffix("/v1").rstrip("/")
    if _is_comfyui(model):
        # ComfyUI serves neither /health nor /v1/models — the two endpoints the
        # fallthrough below tries. Its own readiness signal is /system_stats.
        from ..images.comfyui_client import is_reachable as comfyui_reachable
        return comfyui_reachable(base, timeout=timeout)
    if model.engine == "whisper-server":
        # whisper.cpp server has no /health; GET / returns 200 once loaded.
        # Engine-specific, not `_is_whisper` (backend == "whisper") — a
        # whisper-*shaped* backend on a different engine (e.g. Parakeet's
        # `engine: parakeet-server`) has its own real /health route.
        try:
            r = get_sync_client().get(f"{base}/", timeout=timeout)
            return r.status_code == 200
        except Exception:
            return False
    if model.engine == "tts-server":
        # tts_server.py answers /health with 200 the instant the process
        # starts, before the engine finishes loading in its background
        # thread — the body's `ready` flag is the real signal. A
        # bare status-code check would let ensure_ready return early and
        # the first request into a cold on-demand row hit the shim's own
        # 503 "still loading" instead of waiting here.
        try:
            r = get_sync_client().get(f"{base}/health", timeout=timeout)
            return r.status_code == 200 and bool(r.json().get("ready"))
        except Exception:
            return False
    try:
        r = get_sync_client().get(f"{base}/health", timeout=timeout)
        if r.status_code == 200:
            return True
    except Exception:
        pass
    # llama-server /v1/models is always available once loaded
    try:
        r = get_sync_client().get(f"{model.url}/models", timeout=timeout)
        return r.status_code == 200
    except Exception:
        return False


def probe_health(model: Model, timeout: float = 1.5) -> Optional[Dict[str, Any]]:
    """GET the backend's own ``/health`` and return the parsed JSON body, or
    ``None`` if unreachable / non-JSON.

    Unlike :func:`is_reachable` (a boolean liveness gate used everywhere),
    this is for callers that need a field out of the body itself — e.g. the
    admin Models tab reading ``tts_server.py``'s reported ``device``
    (cuda/cpu/mps) off a running TTS backend's ``/health``.
    """
    if not model.url:
        return None
    base = model.url.removesuffix("/v1").rstrip("/")
    try:
        r = get_sync_client().get(f"{base}/health", timeout=timeout)
        if r.status_code == 200:
            body = r.json()
            return body if isinstance(body, dict) else None
    except Exception:
        pass
    return None


def log_lines(model_id: str, limit: int = LOG_TAIL_LINES) -> list[str]:
    """Tail of the backend's log file (``data/logs/backend-<id>.log``).

    Reads the file the child writes its stdout/stderr to, so it works for
    a backend we spawned *and* one we inherited across a hub restart (the
    child owns the fd). Returns ``[]`` if the backend has never started.
    """
    path = _log_path(model_id)
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        return []
    except OSError:
        return []
    return lines[-limit:] if limit else lines


def _whisper_boost_args(existing_args: list[str]) -> list[str]:
    """Return extra whisper-server args to enable vocabulary boosting.

    When a whisper row opts into ``--carry-initial-prompt`` (which is only
    honoured with ``--max-context > 0`` — proven on v1.8.6), source the
    initial prompt from the committed dictionary's ``boost_terms`` so the
    boosting vocabulary lives in one place
    (``config/transcription_glossary.json``, shared with the
    replacement rules). The vocabulary is ranked and capped to a token
    budget, and any dropped terms are logged. No-op if boosting isn't
    requested or the row already supplies its own ``--prompt``.
    """
    if "--carry-initial-prompt" not in existing_args or "--prompt" in existing_args:
        return []
    from ..audio.transcription_glossary import build_boost_plan

    plan = build_boost_plan()
    if plan.dropped:
        # security-exempt: "tokens" here are prompt-length counts and the dropped terms are glossary words, not credentials
        logging.getLogger(__name__).info(
            "ℹ️ whisper boost prompt over budget (~%d/%d tokens): dropped %d term(s): %s",
            plan.total_tokens, plan.budget, len(plan.dropped), ", ".join(plan.dropped),
        )
    if not plan.prompt:
        return []
    return ["--prompt", plan.prompt]


def build_command(model: Model) -> list[str]:
    # TTS rows run the in-repo FastAPI shim (src/tts_server), which owns the
    # heavy engine (Chatterbox in-process / Orpheus via a llama-server child).
    # Checked first: a chatterbox row has no model_path (weights come from the
    # HF cache), so it must skip the model_path guard below.
    if model.engine == "tts-server":
        cmd = [sys.executable, "-m", "src.tts_server", "--model-id", model.id]
        cmd.extend(model.args or [])
        return cmd

    # Parakeet: the in-repo FastAPI shim (src/parakeet_server) owns a
    # persistent FluidAudio Swift subprocess. No model_path — the CoreML
    # weights are fetched/cached by FluidAudio itself on first load, not by
    # this repo's download_models.py, so it must skip the model_path guard
    # below same as the tts-server branch above.
    if model.engine == "parakeet-server":
        cmd = [sys.executable, "-m", "src.parakeet_server", "--model-id", model.id]
        cmd.extend(model.args or [])
        return cmd

    if not model.model_path:
        raise RuntimeError(f"model {model.id} has no model_path")
    model_path = (PROJECT_ROOT / model.model_path).resolve()

    # ComfyUI — the local image-generation engine. Unlike every other
    # engine here the checkpoint is *not* a command-line argument: ComfyUI
    # discovers weights through the `extra_model_paths.yaml` the installer
    # generates, and the workflow graph names the checkpoint by filename (see
    # src/comfyui_client.checkpoint_name_for). The model_path resolved above is
    # still checked so a missing 17 GB download fails here with an actionable
    # message rather than as an opaque node error mid-generation.
    if _is_comfyui(model):
        return _comfyui_command(model, model_path)

    if _is_whisper(model):
        return _whisper_command(model, model_path)

    bin_path = llama_server_binary()
    if not bin_path.exists():
        raise RuntimeError(f"llama-server not found at {bin_path} - run scripts/install_llama_cpp.py")
    if not model_path.exists():
        raise RuntimeError(f"GGUF not found at {model_path} - run scripts/download_models.py --only {model.id}")
    # Loopback only: llama-server has no auth, the hub is its only client and
    # peer hosts reach the model through this hub's own authenticated port.
    cmd = [
        str(bin_path),
        "-m", str(model_path),
        "--host", "127.0.0.1",
        "--port", str(model.port),
    ]
    cmd.extend(model.args or [])
    return cmd


def _comfyui_command(model: Model, model_path: Path) -> list[str]:
    """ComfyUI spawn command with a per-model user and temp directory."""
    py = comfyui_python()
    if not py.exists():
        raise RuntimeError(
            f"ComfyUI venv not found at {py} - run scripts/install_comfyui.py"
        )
    if not model_path.exists():
        raise RuntimeError(
            f"checkpoint not found at {model_path} - run "
            f"scripts/download_models.py --only {model.id}"
        )
    # Per-model runtime state. Several image rows each own their own
    # ComfyUI process, and ComfyUI keeps a SQLite database plus settings in
    # its user directory — a *shared* one means the second instance loses
    # the race with "Could not acquire lock on database ... Another ComfyUI
    # process may already be using it" and starts degraded. The temp dir is
    # separated for the same reason: it holds the PreviewImage output this
    # hub then fetches, and one instance's startup cleanup must not delete
    # another's in-flight result.
    # ComfyUI validates these paths at argument-parse time and refuses to
    # start if they do not already exist, so create them here rather than
    # leaving the first spawn to fail with an argparse error.
    state_dir = PROJECT_ROOT / "data" / "comfyui" / model.id
    for sub in ("user", "temp"):
        (state_dir / sub).mkdir(parents=True, exist_ok=True)
    cmd = [
        str(py), str(VENDOR_COMFYUI / "main.py"),
        # Loopback only, like every backend. ComfyUI
        # serves an unauthenticated web UI that can read and write the
        # filesystem; the hub is its only client and peer hosts reach image
        # generation through this hub's own API, never ComfyUI's port.
        "--listen", "127.0.0.1",
        "--port", str(model.port),
        # Without this ComfyUI opens a browser tab on every spawn — and this
        # backend is spawned on demand, from a windowless hub process.
        "--disable-auto-launch",
        "--user-directory", str(state_dir / "user"),
        "--temp-directory", str(state_dir / "temp"),
    ]
    cmd.extend(model.args or [])
    return cmd


def _whisper_command(model: Model, model_path: Path) -> list[str]:
    """whisper-server spawn command, with the boost args its own args allow."""
    bin_path = whisper_server_binary()
    if not bin_path.exists():
        raise RuntimeError(
            f"whisper-server not found at {bin_path} - run scripts/install_whisper_cpp.py"
        )
    if not model_path.exists():
        raise RuntimeError(
            f"whisper model not found at {model_path} - run scripts/download_models.py --only {model.id}"
        )
    # Loopback only, for the same reason as llama-server above.
    cmd = [
        str(bin_path),
        "--host", "127.0.0.1",
        "--port", str(model.port),
        "--model", str(model_path),
    ]
    args = list(model.args or [])
    cmd.extend(args)
    cmd.extend(_whisper_boost_args(args))
    return cmd


def start(model_id: str) -> ProcessOutcome:
    model = resolve_model_by_id(model_id)
    if model is None:
        return ProcessOutcome(OutcomeKind.NOT_ENABLED, f"model {model_id!r} not enabled on this host")
    # Chain-aware ownership guard: any host in the model's ordered
    # ``hosts:`` chain may spawn it locally (the failover engine relies on
    # this to bring a model up on a fallback candidate); a host *outside*
    # the chain never does. A bare single-``host:`` row has a one-element
    # chain, so the refusal matches the single-host behaviour.
    chain = list(getattr(model, "hosts", None) or [])
    active = resolve_host()
    if chain and active.id not in chain:
        return ProcessOutcome(OutcomeKind.NOT_OWNER, (
            f"model {model_id!r} is owned by host(s) {chain!r} — "
            "start it there, or via the admin API which proxies this "
            "call automatically"
        ))
    state = _state_for(model_id)

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    # Help the server find the cudart DLLs shipped next to its binary.
    if sys.platform == "win32":
        env["PATH"] = str(vendor_dir_for(model)) + os.pathsep + env.get("PATH", "")

    # ``build_command`` (may raise on a missing binary/model file) and the
    # log roll both stay lazy, deferred to ``build_spawn_spec`` — that
    # callback only runs once the supervisor's own already-running/reachable
    # checks below have both come back negative, so an already-running or
    # adopted backend neither pays a bogus "binary not found" from a stale
    # path nor rolls its log on the way to being told it is already running.
    # Redirect stdout/stderr to a child-owned log file instead of a hub-owned
    # pipe: the child keeps its own fd, so the log survives a hub restart and
    # an inherited backend never writes into a closed pipe (the [Errno 22]
    # class of failure this avoids). The file is also readable on disk and
    # via ``log_lines`` / the admin log endpoint.
    log_file: Optional[Any] = None

    def build_spawn_spec() -> SpawnSpec:
        nonlocal log_file
        cmd = build_command(model)
        log_file = open_for_write(_roll_log(model_id), "ab")
        return SpawnSpec(
            cmd=cmd,
            cwd=PROJECT_ROOT,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=WIN_NEW_GROUP,
        )

    def on_spawned(proc: subprocess.Popen) -> None:
        # The child duplicated the handle at spawn; the hub no longer needs
        # its own copy (and keeping it open would pin the file). Closing it is
        # exactly what makes the log restart-safe — only the child holds the fd.
        log_file.close()
        state.load = LoadRecord(started_at=time.monotonic())

    try:
        outcome = ProcessSupervisor(
            already_running=lambda: is_running(model_id),
            reachable=lambda: is_reachable(model, timeout=LIVENESS_PROBE_TIMEOUT_S),
            external_pid=lambda: external_pid(model_id),
            build_spawn_spec=build_spawn_spec,
            set_process=lambda proc: setattr(state, "proc", proc),
            on_spawned=on_spawned,
            adopt_message="adopted external instance",
            listener_confirmed=lambda holder: holder_confirmed(model, holder),
        ).start()
        # A record left by an earlier process that died describes nothing
        # once someone else's process serves the port or no spawn happened.
        if outcome.kind in (OutcomeKind.ADOPTED, OutcomeKind.LAUNCH_FAILED):
            state.load = None
        return outcome
    finally:
        if log_file is not None and not log_file.closed:
            log_file.close()


def stop(model_id: str) -> ProcessOutcome:
    state = _state_for(model_id)
    p = state.proc
    # Inherited backend: we hold no Popen handle — taskkill the PID directly.
    if p is None:
        if _inherited_alive(state):
            pid_ = int(state.inherited_pid)
            ok, msg = kill_pid(pid_)
            if not ok:
                # The PID is kept: a survivor stays ours, and Stop can retry it.
                logging.getLogger(__name__).warning("⚠️ stop %s: PID %s survived: %s", model_id, pid_, msg)
                return ProcessOutcome(OutcomeKind.STOP_FAILED, msg, pid_)
            state.inherited_pid = None
            state.inherited_create_time = None
            state.load = None
            return ProcessOutcome(OutcomeKind.STOPPED, msg, pid_)
        # Stopping a process that already died acknowledges the failure.
        state.load = None
        return ProcessOutcome(OutcomeKind.NOT_RUNNING, "not running")
    if p.poll() is not None:
        state.proc = None
        state.load = None
        return ProcessOutcome(OutcomeKind.NOT_RUNNING, "not running")
    outcome = ProcessSupervisor.stop_popen(
        p,
        terminate_timeout=STOP_TERMINATE_TIMEOUT_S,
        kill_timeout=STOP_KILL_TIMEOUT_S,
    )
    if outcome.kind is OutcomeKind.STOPPED:
        state.proc = None
        state.load = None
    else:
        logging.getLogger(__name__).warning("⚠️ stop %s: PID %s survived: %s", model_id, p.pid, outcome.detail)
    return outcome


def inherit_running_backends() -> int:
    """Adopt any model-backend process the hub finds on one of its ports.

    Called once at hub startup. Without this, a hub restart leaves the
    previous hub's children alive on their ports — the new hub sees
    them as "external" (adopted) and the UI shows the disabled-Stop
    state. With inheritance, the new hub treats them as ours, the UI
    shows them as running, and Stop force-kills the PID directly.

    Returns the number of backends inherited.
    """
    from .server_process import snapshot_listening_pids

    try:
        import psutil
    except ImportError:
        return 0

    listening = snapshot_listening_pids()
    if listening is None:
        # Snapshot itself failed (already logged there) — we cannot tell
        # which ports are bound, so adopt nothing rather than guess. Note
        # this loudly: a silent 0 here reads as "nothing to inherit" when
        # the real answer is "couldn't check".
        logging.getLogger(__name__).warning(
            "inherit_running_backends: listening-port snapshot unknown — "
            "adopting nothing this restart"
        )
        return 0
    count = 0
    for m in local_models():
        if m.backend not in SPAWNABLE_BACKENDS:
            continue
        if not m.port:
            continue
        if is_running(m.id):
            continue  # already ours (Popen or earlier-inherited)
        pids = listening.get(m.port) or []
        if not pids:
            continue
        candidate = pids[0]
        try:
            proc = psutil.Process(candidate)
            exe = (proc.exe() or "").lower()
            try:
                cmdline = list(proc.cmdline() or [])
            except (psutil.AccessDenied, OSError):
                cmdline = []
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
        if _looks_like_backend_binary(exe, m, cmdline):
            state = _state_for(m.id)
            state.inherited_pid = candidate
            try:
                state.inherited_create_time = proc.create_time()
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                state.inherited_create_time = None
            # Not yet seen answering: the previous hub may have died mid-load.
            # A foreign sibling's server (voice-transcriber's whisper-server)
            # gets no record: its exit is that app's choice, not a failure.
            if not inherited_foreign(m.id):
                state.load = LoadRecord(started_at=time.monotonic())
            count += 1
            logging.getLogger(__name__).info(
                "📎 Inherited %s on :%s (PID %s) — log tail at %s",
                m.id, m.port, candidate, _log_path(m.id),
            )
    return count


def _looks_like_backend_binary(
    exe: str, model: "Model", cmdline: Optional[list[str]] = None,
) -> bool:
    """Heuristic: does this process look like the one we'd spawn for ``model``?

    ``cmdline`` is needed because ``exe`` alone is not enough for the
    Python-hosted engines on Windows: a venv's ``Scripts/python.exe`` is a
    *redirector*, so ``psutil.Process.exe()`` reports the base interpreter
    (``…/pythoncore-3.14-64/python.exe``) while only ``cmdline()[0]`` carries
    the venv path. Matching on ``exe`` alone therefore never fires, the backend
    is never inherited across a hub restart, and — because ``stop()`` can only
    stop what it owns or inherited — its idle-unload watchdog can never
    reclaim the VRAM.
    """
    exe = (exe or "").lower()
    if model.engine == "whisper-server":
        # Engine-specific, not `model.backend == "whisper"` — a whisper-
        # *shaped* backend on a different engine (e.g. Parakeet's
        # `engine: parakeet-server`, a `python -m src.parakeet_server`
        # process) never spawns whisper-server.exe and would otherwise
        # never match here, falling through to "external" on every restart.
        return "whisper-server" in exe or exe.endswith("whisper-server.exe")
    if _is_comfyui(model):
        # ComfyUI runs as a plain python.exe, so the generic "python" test below
        # would adopt *any* python process squatting the port. Scope it to this
        # repo's own vendored install by looking for that path on the command
        # line (see the redirector note above for why not `exe`).
        joined = " ".join(cmdline or []).lower()
        return (
            str(VENDOR_COMFYUI).lower() in joined
            or exe == str(comfyui_python()).lower()
        )
    # tts-server and parakeet-server run as ``python -m src.<module>`` —
    # recognise pythonw too.
    if model.engine in _PYTHON_HOSTED_ENGINES:
        return "python" in exe
    # Every other engine is llama.cpp's llama-server. A python process on a
    # llama port is a stranger, not the backend.
    return "llama-server" in exe


def resolve_model_by_id(model_id: str) -> Optional[Model]:
    for m in enabled_models():
        if m.id == model_id:
            return m
    return None


def resolve_model_for_engine(model_id: str, expected_engine: str) -> Model:
    """Resolve ``model_id`` and assert it's wired to ``expected_engine``, or
    raise ``SystemExit`` with a message naming the mismatch.

    Shared by the shim servers each of which handles exactly one engine —
    ``parakeet_server.py`` (``parakeet-server``), ``tts_server.py``
    (``tts-server``). ``SystemExit`` (not a plain exception) because
    every caller is a ``build_app(model_id)`` bring-up path meant to abort
    the process on a config mismatch, not to be caught and handled.
    """
    model = resolve_model_by_id(model_id)
    if model is None:
        raise SystemExit(
            f"model {model_id!r} not enabled on this host — "
            f"add it to the host's enabled list in config/models.yaml"
        )
    if model.engine != expected_engine:
        raise SystemExit(
            f"model {model_id!r} has engine={model.engine!r}; "
            f"only engine={expected_engine} is supported here"
        )
    return model


def running_backends() -> Dict[str, Model]:
    """Return {model_id: Model} for each local backend whose process is alive."""
    out: Dict[str, Model] = {}
    for m in local_models():
        if m.backend in SPAWNABLE_BACKENDS and is_running(m.id):
            out[m.id] = m
    return out


def spawned_backends() -> Dict[str, Model]:
    """{model_id: Model} for each local backend this hub spawned and still owns.

    Narrower than :func:`running_backends`: an inherited backend is excluded.
    Another hub or a launcher started it, so this hub's shutdown leaves it running.
    """
    out: Dict[str, Model] = {}
    for m in local_models():
        p = _state_for(m.id).proc
        if m.backend in SPAWNABLE_BACKENDS and p is not None and p.poll() is None:
            out[m.id] = m
    return out


def external_pid(model_id: str) -> Optional[int]:
    """PID holding *model_id*'s port if it isn't us, else ``None``."""
    model = resolve_model_by_id(model_id)
    if model is None or model.port is None:
        return None
    return resolve_external_pid(is_running(model_id), model.port)


def force_stop_external(model_id: str) -> tuple[bool, str]:
    """Force-kill whoever currently holds *model_id*'s port, if it's not us."""
    target = external_pid(model_id)
    if target is None:
        return False, "no external process on this model's port"
    return kill_pid(target)
