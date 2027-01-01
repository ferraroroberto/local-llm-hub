"""LoopWatch: a blocked event loop is logged once, with the stack it is stuck in.

The detection runs on a fake clock and a fake stack reader, so the unit tests
need no real waiting; one test blocks a real loop to prove the stack names the
blocking call.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, List

import pytest

from src.health.probes.loop_watch import LoopWatch
from tests._worker_loop import run_on_worker_thread as _run


def _watch(now: List[float]) -> LoopWatch:
    return LoopWatch(threshold_s=0.5, clock=lambda: now[0], stack_of=lambda _tid: "FAKE STACK")


def _unanswered(_beat: Callable[[], None]) -> None:
    """A post the loop never gets to."""


def test_a_turning_loop_is_never_reported(caplog: pytest.LogCaptureFixture) -> None:
    now = [0.0]
    watch = _watch(now)
    with caplog.at_level(logging.WARNING, logger="src.health.probes.loop_watch"):
        for _ in range(10):
            watch.ping(_unanswered)
            watch.beat()
            now[0] += 0.4  # the watch thread oversleeps; the loop answered at once
            watch.check()
    assert caplog.records == []


def test_a_stall_is_logged_once_with_the_stack_then_closed(caplog: pytest.LogCaptureFixture) -> None:
    now = [0.0]
    watch = _watch(now)
    with caplog.at_level(logging.WARNING, logger="src.health.probes.loop_watch"):
        watch.ping(_unanswered)
        now[0] = 0.6
        watch.check()
        now[0] = 2.0
        watch.check()  # still the same stall: no second stack
        now[0] = 3.0
        watch.beat()
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 2
    assert "event loop blocked" in messages[0] and "FAKE STACK" in messages[0]
    assert "unblocked after 3.0 s" in messages[1]


def test_a_second_stall_is_reported_again(caplog: pytest.LogCaptureFixture) -> None:
    now = [0.0]
    watch = _watch(now)
    with caplog.at_level(logging.WARNING, logger="src.health.probes.loop_watch"):
        for start in (0.0, 10.0):
            now[0] = start
            watch.beat()
            watch.ping(_unanswered)
            now[0] = start + 0.6
            watch.check()
            now[0] = start + 1.0
            watch.beat()
    assert sum("event loop blocked" in r.getMessage() for r in caplog.records) == 2


@pytest.mark.parametrize("block_at", [0.001, 0.05, 0.099])
def test_a_0_3_s_block_is_reported_once_wherever_it_starts(
    block_at: float, caplog: pytest.LogCaptureFixture
) -> None:
    now = [0.0]
    watch = LoopWatch(clock=lambda: now[0], stack_of=lambda _tid: "FAKE STACK")
    block_end = block_at + 0.3
    pending: List[Callable[[], None]] = []
    with caplog.at_level(logging.WARNING, logger="src.health.probes.loop_watch"):
        for tick in range(1, 8):
            wake = tick * 0.1
            if pending and wake >= block_end:  # the block is over: the loop answers
                now[0] = block_end
                pending.pop()()
            now[0] = wake
            watch.check()
            watch.ping(pending.append)
            if pending and not block_at <= wake < block_end:
                pending.pop()()
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 2, messages
    assert "FAKE STACK" in messages[0]
    assert "unblocked after 0.3 s" in messages[1] or "unblocked after 0.4 s" in messages[1]


def _block_the_loop_here() -> None:
    time.sleep(0.5)


def test_the_logged_stack_names_the_blocking_call(caplog: pytest.LogCaptureFixture) -> None:
    watch = LoopWatch(interval_s=0.02, threshold_s=0.15)

    async def scenario() -> None:
        watch.start()
        try:
            await asyncio.sleep(0.1)
            _block_the_loop_here()
            await asyncio.sleep(0.1)
        finally:
            watch.stop()

    with caplog.at_level(logging.WARNING, logger="src.health.probes.loop_watch"):
        _run(scenario(), timeout=10)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "_block_the_loop_here" in text
    assert "unblocked after" in text


class _IdleLoopLateWatcher:
    """Stands in for both the loop and the watch thread's stop event, on a fake clock.

    The idle loop answers each heartbeat as soon as it is posted; every wait of
    the watch thread then returns 0.3 s late, as in a throttled process.
    """

    def __init__(self, rounds: int) -> None:
        self.now = 0.0
        self._rounds = rounds
        self._posted: List[Callable[[], None]] = []

    def call_soon_threadsafe(self, callback: Callable[[], None]) -> None:
        self._posted.append(callback)

    def wait(self, timeout: float) -> bool:
        while self._posted:
            self._posted.pop()()
        self.now += timeout + 0.3
        self._rounds -= 1
        return self._rounds < 0


def test_a_late_watch_thread_does_not_report_an_idle_loop(caplog: pytest.LogCaptureFixture) -> None:
    fake = _IdleLoopLateWatcher(rounds=10)
    watch = LoopWatch(clock=lambda: fake.now, stack_of=lambda _tid: "IDLE STACK")
    watch._loop = fake
    watch._stop = fake
    with caplog.at_level(logging.WARNING, logger="src.health.probes.loop_watch"):
        watch._run()
    assert caplog.records == []
