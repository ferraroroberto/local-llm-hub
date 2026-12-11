"""Join background work before asserting on it: threads, futures, thread pools and asyncio tasks.

A test that starts background work and then reads the result is racing it, and polling with
`sleep` only moves the race to a slower runner. These two calls block on the work's own handle,
bounded by a timeout that names what did not finish:

    join(thread_or_future_or_pool)            # from a plain test
    await join_async(task_or_live_task_set)   # on the event loop that runs the tasks

Both also take a collection of handles, and re-raise the exception the work ended with.

Vendor-verbatim (manifest key `join_background`), stdlib-only, Python 3.9.
The rule and the limits: docs/join-not-poll.md in the scaffold.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Collection
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Any

DEFAULT_TIMEOUT_S = 30.0


class JoinError(AssertionError):
    """Background work could not be joined: it ran past the bound, was cancelled, or is out of reach."""


def _late(what: object, timeout: float) -> JoinError:
    return JoinError(f"background work still running after {timeout:g}s: {what!r}")


def _raise_first_failure(futures: Collection[Any]) -> None:
    """Re-raise the first failure, reading them all so asyncio logs none as never retrieved."""
    errors: list[BaseException] = []
    for future in futures:
        if future.cancelled():
            errors.append(JoinError(f"background work was cancelled before it finished: {future!r}"))
        elif (error := future.exception()) is not None:
            errors.append(error)
    if errors:
        raise errors[0]


def _drain(pool: ThreadPoolExecutor, remaining: float, timeout: float) -> None:
    """Wait for every call already submitted: one barrier task per worker meets only once all are free."""
    size = pool._max_workers
    barrier = threading.Barrier(size)
    markers = [pool.submit(barrier.wait, remaining) for _ in range(size)]
    done, late = wait(markers, remaining)
    if late or any(marker.exception() for marker in done):
        barrier.abort()  # frees the workers already parked on it
        for marker in late:
            marker.cancel()
        raise _late(pool, timeout)


def join(job: Any, *, timeout: float = DEFAULT_TIMEOUT_S) -> Any:
    """Block until `job` has finished; return a single future's result, else None.

    `job` is a `Thread`, a `concurrent.futures.Future`, a `ThreadPoolExecutor` (every call already
    on it) or a collection of those, read again until nothing new has appeared in it. A thread's
    own exception is not on its handle: submit the work to an executor to have it raised here.
    """
    single = isinstance(job, (threading.Thread, Future, ThreadPoolExecutor))
    deadline = time.monotonic() + timeout
    joined: dict[int, Any] = {}  # by id; holding the handle keeps its id from being reused
    while True:
        fresh = [item for item in ([job] if single else list(job)) if id(item) not in joined]
        if not fresh:
            break
        for item in fresh:
            remaining = max(0.0, deadline - time.monotonic())
            if isinstance(item, threading.Thread):
                item.join(remaining)
                if item.is_alive():
                    raise _late(item, timeout)
            elif isinstance(item, Future):
                if wait([item], remaining).not_done:
                    raise _late(item, timeout)
            elif isinstance(item, ThreadPoolExecutor):
                _drain(item, remaining, timeout)
            else:
                raise TypeError(f"join() takes a Thread, Future or ThreadPoolExecutor, not {item!r}"
                                " (asyncio work goes to join_async)")
            joined[id(item)] = item
    _raise_first_failure([item for item in joined.values() if isinstance(item, Future)])
    return job.result() if isinstance(job, Future) else None


async def join_async(job: Any, *, timeout: float = DEFAULT_TIMEOUT_S) -> Any:
    """Await until `job` has finished; return a single task's result, else None.

    `job` is an `asyncio` task or future, or a collection of them. A live collection (the set an
    app keeps its tasks in) is read again until nothing in it is left running. Run it on the loop
    that owns the tasks: a task of another loop cannot be joined, and nothing is cancelled here.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    single = asyncio.isfuture(job)
    seen: dict[int, Any] = {}
    while True:
        for item in [job] if single else list(job):
            if not asyncio.isfuture(item):
                raise TypeError(f"join_async() takes tasks or asyncio futures, not {item!r}"
                                " (threads and thread futures go to join)")
            seen.setdefault(id(item), item)
        pending = [item for item in seen.values() if not item.done()]
        if not pending:
            break
        foreign = [item for item in pending if item.get_loop() is not loop]
        if foreign:
            raise JoinError(f"cannot join work of another event loop: {foreign[0]!r}. A test client that runs "
                            "each request on its own loop cancels what the request left behind; hold one loop "
                            "for the whole test.")
        _, late = await asyncio.wait(pending, timeout=max(0.0, deadline - loop.time()))
        if late:
            raise _late(next(iter(late)), timeout)
    _raise_first_failure(seen.values())
    return job.result() if single else None
