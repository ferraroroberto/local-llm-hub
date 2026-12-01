"""Sampler stop semantics with the tick and the grace window injected.

A stop that outlives the grace window falls back to cancelling the capture
task, but cancelling an ``asyncio.to_thread`` await never stops the worker
thread. These tests hold that worker at a chosen point with a threading event
the test controls, so the race is reproduced deterministically rather than by
loading the CPU until a real tick runs long."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from src.diagnostics import sampler, store

_WAIT_S = 5.0


def _sample() -> store.SystemSample:
    return store.SystemSample(
        ts=time.time(), cpu_percent=10.0, per_core=[10.0], load_avg=None,
        ram={"used_gb": 4.0, "total_gb": 16.0, "percent": 25.0},
        swap={"used_gb": 0.0, "total_gb": 8.0, "percent": 0.0},
        disk={"used_gb": 10.0, "total_gb": 500.0, "percent": 2.0},
        disk_io={}, net_io={}, gpus=[], process_count=0,
    )


@pytest.fixture()
def slow_world(tmp_path, monkeypatch):
    """Isolated store, no CPU priming, and a grace window far shorter than
    the tick the test is about to hold open."""
    store.set_db_path(tmp_path / "diag.db")
    monkeypatch.setattr(sampler.attribution, "prime_cpu_percent", lambda: None)
    monkeypatch.setattr(sampler, "_STOP_GRACE_S", 0.1)

    finished = threading.Event()
    real_write_tick = sampler._write_tick

    def _tracked_write_tick(run_id):
        try:
            return real_write_tick(run_id)
        finally:
            finished.set()

    monkeypatch.setattr(sampler, "_write_tick", _tracked_write_tick)
    yield finished
    store.set_db_path(None)


async def _start_and_wait(entered: threading.Event) -> str:
    await sampler.start_run(interval_s=5, duration_s=600)
    run_id = sampler.active_run().run_id
    assert await asyncio.to_thread(entered.wait, _WAIT_S), "the tick never started"
    return run_id


def _assert_closed(run_id: str) -> None:
    run = store.get_run(run_id)
    assert run["status"] == "stopped"
    assert run["verdict_level"] is not None, "the finalize (verdict) was skipped"


def test_tick_still_collecting_after_stop_never_writes(slow_world, monkeypatch):
    """The worker is mid-collection when the grace window runs out: its
    sample must be dropped, not written after stop returned."""
    finished = slow_world
    entered, release = threading.Event(), threading.Event()

    def _slow_collect():
        entered.set()
        release.wait(_WAIT_S)
        return _sample(), [], [], False

    monkeypatch.setattr(sampler, "_collect_tick", _slow_collect)

    async def scenario():
        run_id = await _start_and_wait(entered)
        assert (await sampler.stop_run())["stopped"] is True
        settled = len(store.samples(run_id))
        release.set()
        assert await asyncio.to_thread(finished.wait, _WAIT_S), "the worker never finished"
        return run_id, settled

    run_id, settled = asyncio.run(scenario())
    assert settled == 0
    assert len(store.samples(run_id)) == settled, "a write landed after stop returned"
    _assert_closed(run_id)


def test_tick_mid_write_at_stop_completes_before_stop_returns(slow_world, monkeypatch):
    """The worker is inside the store write when the grace window runs out:
    stop must wait for that write, so the row count it leaves is final."""
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(sampler, "_collect_tick", lambda: (_sample(), [], [], False))
    real_write = store.write_sample

    def _slow_write(*args, **kwargs):
        entered.set()
        release.wait(_WAIT_S)
        return real_write(*args, **kwargs)

    monkeypatch.setattr(store, "write_sample", _slow_write)

    async def scenario():
        run_id = await _start_and_wait(entered)
        # Released from another thread while stop is waiting on the write.
        threading.Timer(0.3, release.set).start()
        assert (await sampler.stop_run())["stopped"] is True
        settled = len(store.samples(run_id))
        await asyncio.sleep(0.5)
        return run_id, settled

    run_id, settled = asyncio.run(scenario())
    assert settled == 1, "stop returned before the in-flight write finished"
    assert len(store.samples(run_id)) == settled
    _assert_closed(run_id)


# ------------------------------------------------- a snapshot is a capture too
#
# A one-shot measures for over a second. The tick is held open on a threading
# event so every overlapping call lands inside that window.


@pytest.fixture()
def snapshot_world(tmp_path, monkeypatch):
    """Isolated store, no CPU priming or storage walk. The first tick waits
    for ``release``; later ticks return at once, so a capture that wrongly
    starts alongside the snapshot cannot wedge the test."""
    store.set_db_path(tmp_path / "diag.db")
    monkeypatch.setattr(sampler.attribution, "prime_cpu_percent", lambda: None)
    monkeypatch.setattr(sampler.storage, "collect", lambda: {})
    entered, release = threading.Event(), threading.Event()

    def _held_collect():
        if not entered.is_set():
            entered.set()
            release.wait(_WAIT_S)
        return _sample(), [], [], False

    monkeypatch.setattr(sampler, "_collect_tick", _held_collect)
    yield entered, release
    release.set()
    store.set_db_path(None)


def test_snapshot_in_flight_refuses_every_other_capture(snapshot_world):
    entered, release = snapshot_world

    async def scenario():
        snapshot = asyncio.create_task(sampler.one_shot())
        assert await asyncio.to_thread(entered.wait, _WAIT_S), "the tick never started"
        try:
            with pytest.raises(RuntimeError, match="a capture is already running"):
                await sampler.start_run(interval_s=5, duration_s=600)
            with pytest.raises(RuntimeError, match="a capture is already running"):
                await sampler.one_shot()
            assert sampler.is_capturing()
            assert sampler.active_run().as_dict()["snapshot"] is True
            # Nothing to cancel: a stop leaves the snapshot to finish.
            assert await sampler.stop_run() == {"stopped": False}
        finally:
            release.set()
            await sampler.stop_run()
            run_id = (await snapshot)["run_id"]
        assert not sampler.is_capturing()
        return run_id

    run = store.get_run(asyncio.run(scenario()))
    assert run["status"] == "complete"
    assert len(store.list_runs()) == 1, "a refused capture left a run behind"


def test_failed_snapshot_leaves_the_sampler_startable(snapshot_world, monkeypatch):
    def _broken_collect():
        raise OSError("scan failed")

    async def scenario():
        with monkeypatch.context() as patch:
            patch.setattr(sampler, "_collect_tick", _broken_collect)
            with pytest.raises(OSError):
                await sampler.one_shot()
        assert not sampler.is_capturing()
        snapshot_world[0].set()  # no hold for the capture that follows
        await sampler.start_run(interval_s=5, duration_s=600)
        assert (await sampler.stop_run())["stopped"] is True

    asyncio.run(scenario())


def _tracked(monkeypatch, name):
    """Wrap a sampler worker function so a test can wait for its thread."""
    finished = threading.Event()
    real = getattr(sampler, name)

    def _wrapper(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(sampler, name, _wrapper)
    return finished


async def _cancel_snapshot_at(entered: threading.Event) -> str:
    """Start a snapshot, cancel it once its worker is inside ``entered``."""
    snapshot = asyncio.create_task(sampler.one_shot())
    assert await asyncio.to_thread(entered.wait, _WAIT_S), "the worker never started"
    run_id = sampler.active_run().run_id
    snapshot.cancel()
    with pytest.raises(asyncio.CancelledError):
        await snapshot
    assert not sampler.is_capturing()
    return run_id


def test_cancelled_snapshot_is_stopped_and_takes_no_late_tick(snapshot_world, monkeypatch):
    entered, release = snapshot_world
    finished = _tracked(monkeypatch, "_write_tick")

    async def scenario():
        run_id = await _cancel_snapshot_at(entered)
        _assert_closed(run_id)  # closed by the cancel itself, tick still held
        release.set()
        assert await asyncio.to_thread(finished.wait, _WAIT_S), "the worker never finished"
        return run_id

    run_id = asyncio.run(scenario())
    assert store.samples(run_id) == [], "a late tick wrote to the cancelled run"
    _assert_closed(run_id)
    assert store.get_run(run_id)["verdict_level"] == "not_evaluated"


def test_cancelled_snapshot_takes_no_late_storage_section(snapshot_world, monkeypatch):
    """Cancelled during the size walk that follows the tick."""
    snapshot_world[0].set()  # the tick is not held here
    entered, release = threading.Event(), threading.Event()

    def _held_collect_storage():
        entered.set()
        release.wait(_WAIT_S)
        return {"late": True}

    monkeypatch.setattr(sampler.storage, "collect", _held_collect_storage)
    finished = _tracked(monkeypatch, "_save_storage")

    async def scenario():
        run_id = await _cancel_snapshot_at(entered)
        release.set()
        assert await asyncio.to_thread(finished.wait, _WAIT_S), "the worker never finished"
        return run_id

    run_id = asyncio.run(scenario())
    _assert_closed(run_id)
    assert not store.get_run(run_id).get("storage"), "a late storage section landed"


def test_cancel_before_the_completion_write_never_reads_complete(snapshot_world, monkeypatch):
    """Cancelled with the completion thread started but not yet at the store:
    the late completion is dropped, not merely refused by the status table."""
    snapshot_world[0].set()
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    real_write = sampler._write_unless_sealed
    real_finalize = sampler._finalize
    closes = []

    def _spy_finalize(run_id, status, **kwargs):
        closes.append(status)
        return real_finalize(run_id, status, **kwargs)

    monkeypatch.setattr(sampler, "_finalize", _spy_finalize)

    def _held_write(run_id, what, write):
        if what != "completion":
            return real_write(run_id, what, write)
        entered.set()
        release.wait(_WAIT_S)
        try:
            return real_write(run_id, what, write)
        finally:
            finished.set()

    monkeypatch.setattr(sampler, "_write_unless_sealed", _held_write)

    async def scenario():
        run_id = await _cancel_snapshot_at(entered)
        release.set()
        assert await asyncio.to_thread(finished.wait, _WAIT_S), "the worker never finished"
        return run_id

    _assert_closed(asyncio.run(scenario()))
    assert closes == ["stopped"], "a completion was attempted on a cancelled run"


def test_cancel_during_the_completion_write_keeps_the_finished_run(snapshot_world, monkeypatch):
    """The run is already being written as complete: the cancel waits for that
    write and does not try to re-close the run."""
    snapshot_world[0].set()
    entered, release = threading.Event(), threading.Event()
    real_finalize = sampler._finalize
    closes = []

    def _slow_finalize(run_id, status, **kwargs):
        closes.append(status)
        entered.set()
        release.wait(_WAIT_S)
        return real_finalize(run_id, status, **kwargs)

    monkeypatch.setattr(sampler, "_finalize", _slow_finalize)

    async def scenario():
        # Released from another thread while the cancel is waiting on the write.
        threading.Timer(0.3, release.set).start()
        return await _cancel_snapshot_at(entered)

    run = store.get_run(asyncio.run(scenario()))
    assert run["status"] == "complete"
    assert run["verdict_level"] is not None
    assert closes == ["complete"]


# ------------------------------------------------- one event loop after another
#
# The sampler module outlives an event loop (a TestClient or asyncio.run each
# bring their own), so nothing it keeps may stay bound to the first one. Each
# test forces the binding in one loop and then repeats the capture in a second.


@pytest.fixture()
def instant_world(tmp_path, monkeypatch):
    """Isolated store and a tick that returns at once, so the loop reaches its
    interval wait straight away."""
    store.set_db_path(tmp_path / "diag.db")
    monkeypatch.setattr(sampler.attribution, "prime_cpu_percent", lambda: None)
    monkeypatch.setattr(sampler, "_collect_tick", lambda: (_sample(), [], [], False))
    yield
    store.set_db_path(None)


async def _wait_for_interval_sleep() -> sampler.ActiveRun:
    """Return once the active capture is asleep between ticks.

    ``samples_written`` rises in the same event-loop step that enters the wait,
    so seeing it from another task means the loop is already suspended there."""
    run = sampler.active_run()
    deadline = time.monotonic() + _WAIT_S
    while not run.samples_written:
        assert sampler.is_capturing(), "the capture ended before its first tick"
        assert time.monotonic() < deadline, "the first tick never landed"
        await asyncio.sleep(0.01)
    return run


def test_interval_wait_works_in_a_second_event_loop(instant_world):
    async def scenario():
        await sampler.start_run(interval_s=5, duration_s=600)
        run = await _wait_for_interval_sleep()
        assert sampler.is_capturing(), "the interval wait ended the capture"
        assert (await sampler.stop_run())["stopped"] is True
        return run.run_id

    for _ in range(2):
        _assert_closed(asyncio.run(scenario()))


@pytest.mark.parametrize("inserted_first", [False, True], ids=["held", "inserted"])
@pytest.mark.parametrize("begin", [sampler.one_shot, sampler.start_run], ids=["snapshot", "timed"])
def test_capture_cancelled_while_its_row_is_made_closes_it(
    instant_world, monkeypatch, begin, inserted_first
):
    """The cancel lands on the insert's await, either before the row exists or
    after it does but before the caller has learned its id."""
    entered, release, worker_done = threading.Event(), threading.Event(), threading.Event()
    real_create, real_run_on = store.create_run, sampler.run_on

    def _held_create(**kwargs):
        entered.set()
        release.wait(_WAIT_S)
        return real_create(**kwargs)

    async def _tracked_run_on(pool, fn, *args, **kwargs):
        def _call(*a, **k):
            try:
                return fn(*a, **k)
            finally:
                if entered.is_set():  # not the retention prune before it
                    worker_done.set()

        return await real_run_on(pool, _call, *args, **kwargs)

    monkeypatch.setattr(store, "create_run", _held_create)
    monkeypatch.setattr(sampler, "run_on", _tracked_run_on)

    async def scenario():
        capture = asyncio.create_task(begin())
        assert await asyncio.to_thread(entered.wait, _WAIT_S), "the insert never started"
        if inserted_first:
            release.set()
            # Blocks the loop on purpose, so the caller cannot resume first.
            assert worker_done.wait(_WAIT_S), "the insert never finished"
        capture.cancel()
        with pytest.raises(asyncio.CancelledError):
            await capture
        release.set()
        assert await asyncio.to_thread(worker_done.wait, _WAIT_S), "the insert never finished"
        assert not sampler.is_capturing()

    asyncio.run(scenario())
    (run,) = store.list_runs()
    _assert_closed(run["run_id"])


def test_concurrent_starts_work_in_a_second_event_loop(instant_world):
    """Two starts at once contend the run-control lock; the loser must be told
    a capture is running, in every loop."""

    async def scenario():
        results = await asyncio.gather(
            sampler.start_run(interval_s=5, duration_s=600),
            sampler.start_run(interval_s=5, duration_s=600),
            return_exceptions=True,
        )
        try:
            refused = [str(r) for r in results if isinstance(r, BaseException)]
            assert refused == ["a capture is already running"]
        finally:
            await sampler.stop_run()

    for _ in range(2):
        asyncio.run(scenario())
