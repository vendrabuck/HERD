"""The execution service's worker thread pool, started whole before the first request.

Every blocking call the service hands to a thread goes through `asyncio.to_thread`,
which runs it on the event loop's default executor: each sandbox call
(`driver_sandbox.execute_driver_method`, through `execution_service.run_driver_action`,
the NATS consumer, the package validator, and the health scheduler), the driver
package extraction, the dependency install, and the loop's own `getaddrinfo`.

A `concurrent.futures.ThreadPoolExecutor` starts its threads one at a time, as work
arrives, and `submit` queues the work item BEFORE it starts the thread for it. When the
execution container is at its process limit (`EXECUTION_PIDS_LIMIT`, CFG-SBX-4) that
start raises `RuntimeError` out of `submit`, and so out of `asyncio.to_thread`, while
the work item stays queued: the caller records its run failed, and the queued call
runs later anyway, once a worker is free. A pool whose every thread is already
running never starts a thread again: a worker waits on the queue for its next item
and leaves only when the pool is shut down or collected, so `submit` never raises
for a refused start and a call it accepts is a call its caller awaits.

`start_worker_pool` builds that pool at startup (the lifespan, before anything else
calls `asyncio.to_thread`) and installs it as the loop's default executor. A pool that
cannot be started whole is shut down and the startup fails, so the service never
serves with a pool that may still start threads.
"""

from __future__ import annotations

import asyncio
import os
import threading
from concurrent.futures import ThreadPoolExecutor

# The name prefix of the pool's threads.
WORKER_THREAD_PREFIX = "herd-worker"

# The longest `start_worker_pool` waits for every thread of the pool to be running.
START_WAIT_SECONDS = 30.0


class WorkerPoolStartFailed(RuntimeError):
    """The worker pool could not start every one of its threads."""


def worker_pool_size() -> int:
    """How many threads the pool runs: `min(32, os.cpu_count() + 4)`.

    The size CPython gives an executor it builds itself, read from `os.cpu_count()`
    (the host's CPUs, not a container's CPU quota): 6 on a 2-core host, 32 from 28
    cores up. It is also how many sandbox calls run at once, since each holds one
    thread for its whole length; CFG-SBX-4 sizes the container's process limit for
    32.
    """
    return min(32, (os.cpu_count() or 1) + 4)


def _hold(barrier: threading.Barrier) -> int:
    """Wait at `barrier` until every thread of the pool waits there; return this
    thread's identifier. A worker that waits here is not idle, so each of the pool's
    first `size` submissions starts a thread of its own."""
    barrier.wait()
    return threading.get_ident()


async def start_worker_pool(size: int | None = None) -> ThreadPoolExecutor:
    """Start a pool of `size` threads (default `worker_pool_size()`), every one of
    them running before this returns, and install it as the running loop's default
    executor; return it.

    `size` blocking items are submitted, each waiting at one barrier of `size`
    parties, so no worker is idle until all of them run, and the barrier opens only
    when `size` distinct threads wait at it. A start the process cannot make (a
    refused thread start, or a barrier that does not fill within
    `START_WAIT_SECONDS`) shuts the pool down, its queued items cancelled and its
    waiting threads released, and raises `WorkerPoolStartFailed`; the loop's default
    executor is then left as it was.
    """
    if size is None:
        size = worker_pool_size()
    pool = ThreadPoolExecutor(max_workers=size, thread_name_prefix=WORKER_THREAD_PREFIX)
    barrier = threading.Barrier(size, timeout=START_WAIT_SECONDS)
    futures = []
    try:
        for _ in range(size):
            futures.append(pool.submit(_hold, barrier))
        idents = await asyncio.gather(*(asyncio.wrap_future(f) for f in futures))
        if len(set(idents)) != size:
            raise WorkerPoolStartFailed(f"the worker pool ran on {len(set(idents))} threads")
    except BaseException as exc:
        barrier.abort()
        pool.shutdown(wait=False, cancel_futures=True)
        if isinstance(exc, WorkerPoolStartFailed):
            raise
        if isinstance(exc, (RuntimeError, threading.BrokenBarrierError)):
            raise WorkerPoolStartFailed(
                f"the worker pool could not start {size} threads ({type(exc).__name__})"
            ) from exc
        raise
    asyncio.get_running_loop().set_default_executor(pool)
    return pool
