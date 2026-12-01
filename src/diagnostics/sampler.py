"""The on-demand capture loop.

One asyncio task inside the already-running hub, alive only while a capture
is. That is the whole anti-bloat contract: when no run is active, this module
holds a ``None`` and costs nothing — no thread, no timer, no resident process.

A run samples every ``interval_s`` until ``duration_s`` elapses or it is
stopped. Sampling itself (psutil scans, ``nvidia-smi``, SQLite writes) is
blocking work, so each tick is dispatched to the background pool (``run_on``) and never
stalls the hub's request loop.

Only one run may be active at a time, a one-shot snapshot included —
concurrent captures would double the observer effect, reset each other's
per-process CPU windows and interleave confusingly in the store.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import platform
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

import psutil

from src import system_stats
from src.concurrency.pools import BACKGROUND, run_on

from . import attribution, storage, store
from .run_state import RunStatus, settle

logger = logging.getLogger(__name__)

# Bounds. A capture is a diagnostic, not a monitoring daemon: a floor on the
# interval stops a pathological request from turning the sampler into the
# load it is meant to measure, and the duration ceiling stops a forgotten run
# from growing the DB forever.
MIN_INTERVAL_S = 5.0
MAX_INTERVAL_S = 600.0
DEFAULT_INTERVAL_S = 15.0
MAX_DURATION_S = 24 * 3600.0
DEFAULT_DURATION_S = 3600.0


@dataclass
class ActiveRun:
    run_id: str
    started_at: float
    interval_s: float
    duration_s: Optional[float]
    trigger: str
    samples_written: int = 0
    last_error: str = ""
    # True once any tick's port scan succeeded (even if it found nothing). Its
    # inverse over a run with samples means every scan was denied — recorded as
    # coverage so a blind port table never reads as "nothing listening".
    ports_ok_seen: bool = False
    # Set to ask the loop to finish its current tick and exit (see stop_run).
    # One per run: an asyncio.Event stays bound to the first event loop that
    # waits on it, and a fresh run can never see an earlier run's stop.
    stop_requested: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def is_snapshot(self) -> bool:
        """A one-shot: one tick awaited by its caller, with no task to stop.
        A timed run's duration is open-ended or at least one interval."""
        return self.duration_s == 0

    @property
    def deadline(self) -> Optional[float]:
        return self.started_at + self.duration_s if self.duration_s else None

    def as_dict(self) -> Dict[str, Any]:
        now = time.time()
        elapsed = max(0.0, now - self.started_at)
        return {
            "run_id": self.run_id,
            "started_at": self.started_at,
            "interval_s": self.interval_s,
            "duration_s": self.duration_s,
            "trigger": self.trigger,
            "snapshot": self.is_snapshot,
            "elapsed_s": elapsed,
            "remaining_s": max(0.0, self.duration_s - elapsed) if self.duration_s else None,
            "samples_written": self.samples_written,
            "last_error": self.last_error,
        }


_active: Optional[ActiveRun] = None
_task: Optional[asyncio.Task] = None
# Serialises run control. See _control_lock.
_lock: Optional[asyncio.Lock] = None
_lock_loop: Optional[asyncio.AbstractEventLoop] = None
# How long a graceful stop waits before falling back to cancellation.
_STOP_GRACE_S = 30.0
# Serialises a worker thread's store write against sealing its run (see
# _seal_run). Held only around the SQLite writes, never the slow collection, so
# sealing waits at most one short write.
_write_lock = threading.Lock()
_sealed_runs: set[str] = set()
# Bound on how long sealing blocks the event loop behind an in-flight write;
# a write wedged past it is logged rather than hanging the hub.
_SEAL_WAIT_S = 5.0


def _control_lock() -> asyncio.Lock:
    """The run-control lock of the running event loop.

    An ``asyncio.Lock`` stays bound to the first loop that contends it and
    raises in any other, and this module outlives a loop (each ``asyncio.run``
    or app instance brings its own)."""
    global _lock, _lock_loop
    loop = asyncio.get_running_loop()
    if _lock is None or _lock_loop is not loop:
        _lock, _lock_loop = asyncio.Lock(), loop
    return _lock


async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> bool:
    """Sleep, returning early (``True``) if a stop is requested meanwhile."""
    if seconds <= 0:
        return stop.is_set()
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
        return True
    except asyncio.TimeoutError:
        return False


def active_run() -> Optional[ActiveRun]:
    return _active


def is_capturing() -> bool:
    return _active is not None


# ------------------------------------------------------------- one tick


# System CPU is measured over our own short blocking window rather than
# psutil's interval=None mode. That mode reports usage since the *previous
# call in this process*, and the hub's own Hub-tab resource sampler already
# calls it every 2 s — so whichever of the two ran last stole the other's
# delta and diagnostics reported 0.0% CPU on a genuinely busy box. A private
# window is independent of any other caller. It costs 0.5 s inside the worker
# thread (≤10% of the 5 s interval floor, 3% at the 15 s default) and never
# touches the event loop.
_CPU_WINDOW_S = 0.5


def _collect_tick() -> tuple[store.SystemSample, list, list, bool]:
    """Gather one full sample. Runs in a worker thread (blocking psutil).

    The trailing bool is ``ports_denied`` — whether the socket scan was blocked
    by privilege this tick, which storage cannot reconstruct after the fact."""
    processes = attribution.scan_processes()
    ports, ports_denied = attribution.scan_listening_ports(processes)

    try:
        per_core = [float(x) for x in psutil.cpu_percent(interval=_CPU_WINDOW_S, percpu=True)]
        cpu_total = round(sum(per_core) / len(per_core), 1) if per_core else None
    except Exception:  # noqa: BLE001
        per_core, cpu_total = [], None
    load_avg = None
    if hasattr(psutil, "getloadavg"):
        try:
            load_avg = [float(x) for x in psutil.getloadavg()]
        except (OSError, AttributeError):
            load_avg = None

    try:
        sw = psutil.swap_memory()
        gib = 1024 ** 3
        swap = {
            "used_gb": round(sw.used / gib, 2),
            "total_gb": round(sw.total / gib, 2),
            "percent": float(sw.percent),
        }
    except Exception:  # noqa: BLE001
        swap = {}

    sample = store.SystemSample(
        ts=time.time(),
        cpu_percent=cpu_total,
        per_core=per_core,
        load_avg=load_avg,
        ram=system_stats.ram_stats(),
        swap=swap,
        disk=system_stats.disk_stats(),
        disk_io=_io_counters(psutil.disk_io_counters),
        net_io=_io_counters(psutil.net_io_counters),
        gpus=system_stats.gpu_stats(),
        process_count=len(processes),
    )
    return sample, processes, ports, ports_denied


def _io_counters(fn) -> Dict[str, Any]:
    """Cumulative IO counters as a plain dict (deltas are derived at read
    time, so the stored value stays the raw counter)."""
    try:
        counters = fn()
    except Exception:  # noqa: BLE001
        return {}
    if counters is None:
        return {}
    try:
        return {k: v for k, v in counters._asdict().items() if isinstance(v, (int, float))}
    except AttributeError:
        return {}


def _write_tick(run_id: str) -> tuple[int, bool]:
    """Collect + persist one tick. Returns ``(process_count, ports_denied)``."""
    sample, processes, ports, ports_denied = _collect_tick()
    _write_unless_sealed(
        run_id, "sample",
        functools.partial(store.write_sample, run_id, sample, processes, ports),
    )
    return len(processes), ports_denied


def _write_unless_sealed(run_id: str, what: str, write: Callable[[], None]) -> None:
    """Run a worker thread's store write unless ``run_id`` is sealed.

    A run is sealed when its capture ended with a worker possibly still running
    (cancelling an await never stops the thread): writing then would change a
    run the caller was already told was over."""
    with _write_lock:
        if run_id in _sealed_runs:
            logger.info("ℹ️ diagnostics dropped a late %s for closed run %s", what, run_id)
            return
        write()


def _seal_run(run_id: str) -> None:
    """Refuse every later write for ``run_id``, after any write already in
    progress finishes, so the run's row count is final once this returns."""
    acquired = _write_lock.acquire(timeout=_SEAL_WAIT_S)
    try:
        _sealed_runs.add(run_id)
    finally:
        if acquired:
            _write_lock.release()
    if not acquired:
        logger.warning(
            "⚠️ diagnostics write for run %s still in flight after %.0fs — sealing without it",
            run_id, _SEAL_WAIT_S,
        )


# ------------------------------------------------------------- run control


class _NewRun:
    """Hands a new run's id from the thread inserting its row to the caller.

    Cancelling the await never stops that thread, so the row can appear after
    the caller is gone. Whichever of the two finds the other already done
    closes it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._run_id: Optional[str] = None
        self._abandoned = False

    def insert(self, **fields: Any) -> str:
        """Runs in the worker thread."""
        run_id = store.create_run(**fields)
        with self._lock:
            self._run_id = run_id
            abandoned = self._abandoned
        if abandoned:
            _close_cancelled_run(run_id)
        return run_id

    def abandon(self) -> None:
        """Runs in the cancelled caller. Never waits for the insert."""
        with self._lock:
            self._abandoned = True
            run_id = self._run_id
        if run_id is not None:
            _close_cancelled_run(run_id)


async def _create_run(
    *, interval_s: float, duration_s: Optional[float], trigger: str, retention_days: int,
) -> str:
    """Insert this host's run row. A cancel meanwhile closes it as ``stopped``."""
    new_run = _NewRun()
    try:
        return await run_on(
            BACKGROUND,
            new_run.insert,
            machine_id=_machine_id(),
            os_name=f"{platform.system()} {platform.release()}".strip(),
            hostname=socket.gethostname(),
            interval_s=interval_s,
            duration_s=duration_s,
            trigger=trigger,
            params={"retention_days": retention_days, "cpu_count": _cpu_count()},
        )
    except asyncio.CancelledError:
        new_run.abandon()
        raise


async def start_run(
    *,
    interval_s: float = DEFAULT_INTERVAL_S,
    duration_s: Optional[float] = DEFAULT_DURATION_S,
    trigger: str = "manual",
    retention_days: int = 90,
) -> Dict[str, Any]:
    """Begin a capture. Raises ``RuntimeError`` if one is already running."""
    global _active, _task
    async with _control_lock():
        if _active is not None:
            raise RuntimeError("a capture is already running")

        interval = max(MIN_INTERVAL_S, min(MAX_INTERVAL_S, float(interval_s)))
        duration: Optional[float] = None
        if duration_s is not None:
            duration = max(interval, min(MAX_DURATION_S, float(duration_s)))

        # Opportunistic retention — no timer to keep alive, the prune just
        # rides the action the user already took.
        try:
            await run_on(BACKGROUND, store.prune, retention_days)
        except Exception as exc:  # noqa: BLE001
            logger.warning("⚠️ diagnostics prune failed: %s", exc)

        run_id = await _create_run(
            interval_s=interval, duration_s=duration,
            trigger=trigger, retention_days=retention_days,
        )
        _active = ActiveRun(
            run_id=run_id, started_at=time.time(), interval_s=interval,
            duration_s=duration, trigger=trigger,
        )
        _task = asyncio.create_task(_run_loop(_active))
        logger.info(
            "🔬 diagnostics capture started (run=%s interval=%.0fs duration=%s trigger=%s)",
            run_id, interval, f"{duration:.0f}s" if duration else "open-ended", trigger,
        )
        return _active.as_dict()


async def one_shot(*, retention_days: int = 90, trigger: str = "one-shot") -> Dict[str, Any]:
    """Take a single immediate sample as a complete run.

    Stored exactly like a timed run (one tick), so every reader — summary,
    verdict, drift, export — works on it unchanged. It is the active run until
    it returns; raises ``RuntimeError`` if a capture is already running.

    Cancelling it closes the run as ``stopped``. The marker clears at once, not
    when a worker thread left running returns: sealing already refuses that
    thread's writes, and a wedged scan must not block every later capture."""
    global _active
    async with _control_lock():
        if _active is not None:
            raise RuntimeError("a capture is already running")
        run_id = await _create_run(
            interval_s=0.0, duration_s=0.0,
            trigger=trigger, retention_days=retention_days,
        )
        # Marked inside the lock, measured outside it: the marker is what
        # refuses other captures, so run control never waits on the slow work.
        _active = ActiveRun(
            run_id=run_id, started_at=time.time(), interval_s=0.0,
            duration_s=0.0, trigger=trigger,
        )

    # None until the tick reports back whether its port scan was denied.
    ports_denied: Optional[bool] = None
    try:
        # Prime + settle so per-process CPU is real rather than the 0.0 a cold
        # read returns. (System CPU needs no priming — _collect_tick measures
        # it over its own window.)
        await run_on(BACKGROUND, attribution.prime_cpu_percent)
        await asyncio.sleep(1.0)
        _n, ports_denied = await run_on(BACKGROUND, _write_tick, run_id)
        await run_on(BACKGROUND, _save_storage, run_id)
        # Same finalize path as a timed run — coverage + verdict together.
        await run_on(
            BACKGROUND, _write_unless_sealed, run_id, "completion",
            functools.partial(_finalize, run_id, RunStatus.COMPLETE, ports_denied=ports_denied),
        )
    except asyncio.CancelledError:
        _close_cancelled_run(run_id, ports_denied)
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("⚠️ diagnostics one-shot failed: %s", exc)
        # On this thread: a cancel landing on an await here could skip the close.
        store.finish_run(run_id, status=RunStatus.FAILED)
        raise
    finally:
        _active = None

    logger.info("🔬 diagnostics one-shot captured (run=%s)", run_id)
    return {"run_id": run_id}


def _close_cancelled_run(run_id: str, ports_denied: Optional[bool] = None) -> None:
    """Seal the run of a capture cancelled before it ended, then close it as
    ``stopped``.

    Synchronous because an await in a cancelled task can raise again. A run
    whose completion was already being written when the cancel landed is left
    as it finished."""
    _seal_run(run_id)
    try:
        run = store.get_run(run_id) or {}
        if run.get("status") != RunStatus.RUNNING.value:
            return
        # A stored sample whose port scan never reported back is not known to
        # have read the ports, so it must not count as covered.
        blind = bool(run.get("sample_count")) and ports_denied is not False
        _finalize(run_id, RunStatus.STOPPED, ports_denied=blind)
        logger.info("🔬 diagnostics capture cancelled (run=%s)", run_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("⚠️ diagnostics finalize failed (run=%s): %s", run_id, exc)


async def stop_run() -> Dict[str, Any]:
    """Stop the active capture gracefully, if any. Safe to call when idle, and
    a no-op during a one-shot, which ends on its own.

    Signals the loop and lets it finish the tick it is in, rather than
    cancelling it. Cancelling mid-tick was wrong in a way that only showed up
    under load: the sampler does its work on a worker thread (``run_on``), and
    cancelling the *await* does not stop the worker thread — so a half-written
    sample could still land in SQLite after the caller believed the run was
    over, and the finalize in the loop's ``finally`` could be skipped because
    its own awaits raise ``CancelledError`` too. A graceful stop makes both
    the last write and the finalize deterministic.

    ``cancel()`` remains only as a backstop for a loop that ignores the signal
    (a tick wedged in a syscall), so stopping can never hang forever."""
    global _task
    run = _active
    if run is None or run.is_snapshot:
        return {"stopped": False}
    task = _task
    run.stop_requested.set()
    if task is not None:
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=_STOP_GRACE_S)
        except asyncio.TimeoutError:
            logger.warning("⚠️ diagnostics capture did not stop in %.0fs — cancelling",
                           _STOP_GRACE_S)
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
    _task = None
    return {"stopped": True, "run_id": run.run_id}


async def _run_loop(run: ActiveRun) -> None:
    """The capture task: prime, then tick until the deadline or a stop signal.

    Every tick runs to completion before the loop can exit, so the store is
    never left mid-write (see :func:`stop_run`)."""
    global _active, _task
    stopped = failed = False
    try:
        await run_on(BACKGROUND, attribution.prime_cpu_percent)
        while True:
            if run.stop_requested.is_set():
                stopped = True
                break
            tick_started = time.time()
            deadline = run.deadline
            if deadline is not None and tick_started >= deadline:
                break
            try:
                _n, ports_denied = await run_on(BACKGROUND, _write_tick, run.run_id)
                run.samples_written += 1
                if not ports_denied:
                    run.ports_ok_seen = True
                run.last_error = ""
            except Exception as exc:  # noqa: BLE001
                # A failed tick is recoverable — log, remember, keep sampling.
                # Losing one sample must not end a two-hour capture.
                run.last_error = type(exc).__name__
                logger.warning("⚠️ diagnostics tick failed (run=%s): %s", run.run_id, exc)

            # Subtract the work we just did so the cadence stays honest even
            # when a scan on a busy box takes seconds.
            elapsed = time.time() - tick_started
            sleep_for = max(0.0, run.interval_s - elapsed)
            if deadline is not None:
                sleep_for = min(sleep_for, max(0.0, deadline - time.time()))
                if time.time() + sleep_for >= deadline:
                    await _sleep_or_stop(run.stop_requested, sleep_for)
                    break
            # Interruptible: a stop lands within the signal, not a whole
            # interval later, without cancelling a tick that is mid-write.
            if await _sleep_or_stop(run.stop_requested, sleep_for):
                stopped = True
                break
        if not stopped:
            # Once per run, after sampling: the walks are disk-heavy and would
            # skew the very IO the ticks measure. A stopped run skips it so a
            # stop never waits on a size walk.
            await run_on(BACKGROUND, _save_storage, run.run_id)
    except asyncio.CancelledError:
        stopped = True
        raise
    except Exception as exc:  # noqa: BLE001
        failed = True
        logger.warning("⚠️ diagnostics capture aborted (run=%s): %s", run.run_id, exc)
    finally:
        _active = None
        _task = None
        status = settle(stopped=stopped, failed=failed)
        # Finalize synchronously on this thread rather than through
        # a worker thread: in the cancellation backstop path every *await*
        # here would re-raise CancelledError and silently skip the finalize,
        # leaving the run stuck at "running" forever. These are two short
        # SQLite writes, and the loop is already ending. Sealing first means a
        # worker thread a cancel left running can no longer add a sample
        # behind the finalize.
        _seal_run(run.run_id)
        try:
            # A run that recorded samples but never once read the ports was
            # blind to them throughout — the coverage signal.
            ports_denied = run.samples_written > 0 and not run.ports_ok_seen
            _finalize(run.run_id, status, ports_denied=ports_denied)
        except Exception as exc:  # noqa: BLE001
            logger.warning("⚠️ diagnostics finalize failed (run=%s): %s", run.run_id, exc)
        logger.info(
            "🔬 diagnostics capture %s (run=%s, %d samples)",
            status.value, run.run_id, run.samples_written,
        )


def _save_storage(run_id: str) -> None:
    """Collect and store the run's storage section. Runs in a worker thread
    and never raises: storage is a supplement, so a failure here is logged and
    the run still completes, with the section recorded as unknown."""
    try:
        storage_section = storage.collect()
    except Exception as exc:  # noqa: BLE001
        logger.warning("⚠️ diagnostics storage collection failed (run=%s): %s", run_id, exc)
        storage_section = storage.unknown(f"{type(exc).__name__}: {exc}")
    try:
        _write_unless_sealed(
            run_id, "storage section",
            functools.partial(store.save_storage, run_id, storage_section),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("⚠️ diagnostics storage save failed (run=%s): %s", run_id, exc)


def _finalize(run_id: str, status: RunStatus, *, ports_denied: bool = False) -> None:
    """Close a run, record its coverage, then judge it. Idempotent —
    ``finish_run`` is an UPDATE, coverage is an UPDATE, and the verdict write is
    INSERT OR REPLACE, so a double call is harmless.

    Coverage is written *before* the verdict so the rules can see which
    collectors were blind and decline to score the ones they depend on."""
    store.finish_run(run_id, status=status)
    from . import coverage
    store.save_coverage(run_id, coverage.compute(run_id, ports_denied=ports_denied))
    from . import rules
    rules.evaluate_and_save(run_id)


def _cpu_count() -> int:
    """Logical core count, stored on the run so a summary read on *another*
    machine still normalizes per-process CPU against the right hardware."""
    try:
        return int(psutil.cpu_count(logical=True) or 1)
    except Exception:  # noqa: BLE001
        return 1


def _machine_id() -> str:
    """This host's fleet id, falling back to the hostname off-registry."""
    try:
        from src.host_profile import resolve
        return resolve().id
    except Exception:  # noqa: BLE001
        return socket.gethostname()


# ------------------------------------------------------- scheduled snapshot


_scheduled_task: Optional[asyncio.Task] = None


async def start_scheduled_snapshots(interval_hours: float, retention_days: int = 90) -> None:
    """Start the opt-in periodic one-shot loop (default off).

    This is what makes multi-week trend lines exist without anyone remembering
    to press a button — and it still adds no process: it is one more asyncio
    task in the hub that sleeps between snapshots."""
    global _scheduled_task
    await stop_scheduled_snapshots()
    if interval_hours <= 0:
        return

    async def _loop() -> None:
        period = max(1.0, float(interval_hours)) * 3600.0
        while True:
            await asyncio.sleep(period)
            if _active is not None:
                continue  # a capture in progress already covers this window
            try:
                await one_shot(retention_days=retention_days, trigger="scheduled")
            except Exception as exc:  # noqa: BLE001
                logger.warning("⚠️ scheduled diagnostics snapshot failed: %s", exc)

    _scheduled_task = asyncio.create_task(_loop())
    logger.info("🗓️ diagnostics scheduled snapshots every %.1fh", interval_hours)


async def stop_scheduled_snapshots() -> None:
    global _scheduled_task
    task = _scheduled_task
    _scheduled_task = None
    if task is None:
        return
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):  # noqa: BLE001
        pass


def scheduled_active() -> bool:
    return _scheduled_task is not None and not _scheduled_task.done()
