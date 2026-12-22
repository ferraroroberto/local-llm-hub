"""A hot read answers from memory, refreshes behind the answer, and never serves past its bound.

Time is faked by moving the snapshot's monotonic clock, so no test sleeps.
"""

from __future__ import annotations

import asyncio
from typing import List

import pytest

from src.concurrency import hot_snapshot
from src.concurrency.hot_snapshot import HotSnapshot
from tests._worker_loop import run_on_worker_thread as _run


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(hot_snapshot.time, "monotonic", fake)
    return fake


def _counting_snapshot(builds: List[int], gate: "asyncio.Event | None" = None) -> HotSnapshot[int]:
    async def build() -> int:
        builds.append(len(builds) + 1)
        n = len(builds)
        if gate is not None:
            await gate.wait()
        return n

    return HotSnapshot("test", build, refresh_after_s=2.0, max_age_s=10.0)


def test_a_young_result_is_served_without_a_build(clock: _Clock) -> None:
    builds: List[int] = []
    snap = _counting_snapshot(builds)

    async def scenario() -> List[int]:
        first, _ = await snap.get()
        clock.now += 1.0
        second, age = await snap.get()
        assert age == pytest.approx(1.0)
        return [first, second]

    assert _run(scenario(), timeout=10) == [1, 1]
    assert builds == [1]


def test_an_aging_result_is_served_and_refreshed_behind_the_answer(clock: _Clock) -> None:
    builds: List[int] = []
    snap = _counting_snapshot(builds)

    async def scenario() -> List[int]:
        await snap.get()
        clock.now += 5.0
        served, age = await snap.get()  # answered from memory: no await on the build
        assert age == pytest.approx(5.0)
        await asyncio.sleep(0)  # let the background refresh run
        await asyncio.sleep(0)
        refreshed, _ = await snap.get()
        return [served, refreshed]

    assert _run(scenario(), timeout=10) == [1, 2]
    assert builds == [1, 2]


def test_a_result_past_its_bound_is_rebuilt_inline(clock: _Clock) -> None:
    builds: List[int] = []
    snap = _counting_snapshot(builds)

    async def scenario() -> int:
        await snap.get()
        clock.now += 11.0
        value, age = await snap.get()
        assert age == pytest.approx(0.0)
        return value

    assert _run(scenario(), timeout=10) == 2


def test_concurrent_cold_reads_share_one_build(clock: _Clock) -> None:
    builds: List[int] = []

    async def scenario() -> List[int]:
        gate = asyncio.Event()
        snap = _counting_snapshot(builds, gate)
        readers = [asyncio.ensure_future(snap.get()) for _ in range(5)]
        await asyncio.sleep(0)
        gate.set()
        return [value for value, _ in await asyncio.gather(*readers)]

    assert _run(scenario(), timeout=10) == [1] * 5
    assert builds == [1]


def test_a_write_during_a_build_is_never_hidden_by_it(clock: _Clock) -> None:
    """A build that started before the write answers its caller but is not stored."""
    builds: List[int] = []

    async def scenario() -> List[int]:
        gate = asyncio.Event()
        snap = _counting_snapshot(builds, gate)
        early = asyncio.ensure_future(snap.get())
        await asyncio.sleep(0)
        snap.invalidate()  # the write lands while build 1 is running
        gate.set()
        before_write, _ = await early
        after_write, _ = await snap.get()
        return [before_write, after_write]

    assert _run(scenario(), timeout=10) == [1, 2]


def test_a_failed_build_raises_to_the_reader_and_the_next_read_retries(clock: _Clock) -> None:
    calls: List[int] = []

    async def build() -> int:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("probe failed")
        return 7

    snap: HotSnapshot[int] = HotSnapshot("test", build, refresh_after_s=2.0, max_age_s=10.0)

    async def scenario() -> int:
        with pytest.raises(RuntimeError):
            await snap.get()
        value, _ = await snap.get()
        return value

    assert _run(scenario(), timeout=10) == 7


def test_with_a_wait_a_read_takes_a_quick_rebuild_and_not_a_slow_one() -> None:
    """Real time: a frozen clock would also freeze the event loop's timeout."""
    builds: List[int] = []

    async def scenario() -> List[int]:
        gate = asyncio.Event()
        gate.set()

        async def build() -> int:
            builds.append(len(builds) + 1)
            n = len(builds)
            await gate.wait()
            return n

        snap: HotSnapshot[int] = HotSnapshot(
            "test", build, refresh_after_s=0.0, max_age_s=60.0, wait_s=0.2
        )
        answers = []
        answers.append((await snap.get())[0])
        await asyncio.sleep(0.05)  # past refresh_after on a coarse clock
        answers.append((await snap.get())[0])
        await asyncio.sleep(0.05)
        gate.clear()
        answers.append((await snap.get())[0])  # build 3 is slower than the wait
        gate.set()
        await asyncio.sleep(0.05)
        return answers

    assert _run(scenario(), timeout=10) == [1, 2, 2]
    assert builds == [1, 2, 3]

