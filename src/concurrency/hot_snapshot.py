"""In-memory snapshot of one slow read, refreshed off the request path while it is read.

A page polling a read that probes ports, peers or git pays that cost on every
poll. A :class:`HotSnapshot` answers from the last result instead and refreshes
it behind the answer:

- younger than ``refresh_after_s``: answered from memory, nothing started;
- older, but within ``max_age_s``: answered from memory, and one background
  rebuild starts (single-flight), so the next poll reads fresh data;
- older than ``max_age_s``, never built, or invalidated: rebuilt inline, so a
  result past the staleness bound is never served as current.

With ``wait_s`` set, a read that starts a rebuild waits that long for it and
answers from memory only when the rebuild is slower: the answer stays live while
the read is quick, and a slow one cannot hold the reader.

There is no loop: a refresh starts only when someone reads, so an unwatched
hub probes nothing. The age of a result is measured from the moment its build
*started*, the age of its oldest data. A write in this process calls
:meth:`HotSnapshot.invalidate`; a build already running when that happens
finishes for its own caller but is not stored, so the write's effect is never
hidden behind the result read before it.

All methods run on the event loop. Each event loop gets its own in-flight
build: a task from one loop cannot be awaited from another (the test suite
runs one loop per client).
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Generic, Optional, Tuple, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")

# A build slower than this leaves an info line, so a regression in the read
# shows up in the hub log before it shows up on the phone.
SLOW_BUILD_S = 1.0


class HotSnapshot(Generic[T]):
    """The last result of ``build``, served from memory within its age bounds."""

    def __init__(
        self,
        name: str,
        build: Callable[[], Awaitable[T]],
        *,
        refresh_after_s: float,
        max_age_s: float,
        wait_s: float = 0.0,
    ) -> None:
        self.name = name
        self._build = build
        self.refresh_after_s = refresh_after_s
        self.max_age_s = max_age_s
        self.wait_s = wait_s
        self._value: Optional[T] = None
        self._built_at = 0.0
        self._has_value = False
        # Bumped by invalidate(): a build started under an older generation
        # answers its own caller but never replaces the stored result.
        self._generation = 0
        self._task: Optional[asyncio.Task] = None

    async def get(self) -> Tuple[T, float]:
        """``(result, age in seconds)``, never older than ``max_age_s``."""
        if self._has_value:
            age = time.monotonic() - self._built_at
            if age <= self.max_age_s:
                if age > self.refresh_after_s:
                    build = self._start_build()
                    if self.wait_s:
                        # wait() leaves a slower build running; a failed one
                        # is logged by its callback and the stored result stands.
                        done, _ = await asyncio.wait({build}, timeout=self.wait_s)
                        if done and build.exception() is None:
                            value, started = build.result()
                            return value, max(0.0, time.monotonic() - started)
                return self._value, age  # type: ignore[return-value]
        # shield: a client that disconnects mid-build must not cancel the
        # build other readers are waiting on.
        value, started = await asyncio.shield(self._start_build())
        return value, max(0.0, time.monotonic() - started)

    def invalidate(self) -> None:
        """Drop the stored result: the next read rebuilds inline."""
        self._generation += 1
        self._has_value = False
        self._value = None
        self._task = None

    def _start_build(self) -> asyncio.Task:
        task = self._task
        loop = asyncio.get_running_loop()
        if task is not None and not task.done() and task.get_loop() is loop:
            return task
        # An empty context: the build outlives the request that started it,
        # so its pool time must not be charged to that request's timing.
        task = loop.create_task(
            self._build_and_store(self._generation), context=contextvars.Context()
        )
        task.add_done_callback(self._log_failure)
        self._task = task
        return task

    async def _build_and_store(self, generation: int) -> Tuple[T, float]:
        started = time.monotonic()
        value = await self._build()
        elapsed = time.monotonic() - started
        if elapsed >= SLOW_BUILD_S:
            logger.info("ℹ️ %s snapshot rebuilt in %.2fs", self.name, elapsed)
        if generation == self._generation:
            self._value, self._built_at, self._has_value = value, started, True
        return value, started

    def _log_failure(self, task: asyncio.Task) -> None:
        # Retrieving the exception here also keeps a background refresh's
        # failure from surfacing as "Task exception was never retrieved";
        # an inline reader still gets it raised from get().
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning("⚠️ %s snapshot build failed: %r", self.name, exc)
