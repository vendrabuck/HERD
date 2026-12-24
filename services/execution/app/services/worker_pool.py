"""The execution service's worker thread pool, started whole before the first request.

Every blocking call the service hands to a thread with `asyncio.to_thread` runs on
the event loop's default executor: each sandbox call
(`driver_sandbox.execute_driver_method`, through `execution_service.run_driver_action`,
the NATS consumer, the package validator, and the health scheduler), the driver
package extraction, the dependency install, the judgment of a `configure` call's
arguments (`device_config.judge_on_a_worker`), and the loop's own `getaddrinfo`. The
request dependencies written as plain functions (the token checks) do not: FastAPI
runs them on anyio's own thread pool, which this module does not start (CFG-SBX-12).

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

from app.services.process_bound import NO_LIMIT, TASK_LIMIT_FILES, read_task_limit

# The name prefix of the pool's threads.
WORKER_THREAD_PREFIX = "herd-worker"

# The longest `start_worker_pool` waits for every thread of the pool to be running.
START_WAIT_SECONDS = 30.0

# What the execution container may run besides the pool while the pool starts, counted
# as CFG-SBX-4's sizing counts it: the init and the service's main thread (2), a health
# check probe in flight (its shell and its Python, 2), and the 6 allowed for a reloader
# in development. Below about the pool's size plus this the service cannot start; the
# startup failure's advice names the sum.
STARTUP_TASKS = 10


class WorkerPoolStartFailed(RuntimeError):
    """The worker pool could not start every one of its threads."""


def worker_pool_size() -> int:
    """How many threads the pool runs: `min(32, os.cpu_count() + 4)`.

    The size CPython 3.12 (the image's version) gives an executor it builds itself;
    this function reads `os.cpu_count()`, as CPython 3.12 does (from 3.13 CPython
    reads `os.process_cpu_count()` instead), so the count is the host's CPUs, not a
    container's CPU quota: 6 on a 2-core host, 32 from 28 cores up. It is also how
    many sandbox calls run at once, since each holds one thread for its whole length;
    CFG-SBX-4 sizes the container's process limit for 32.
    """
    return min(32, (os.cpu_count() or 1) + 4)


def _hold(barrier: threading.Barrier) -> int:
    """Wait at `barrier` until every thread of the pool waits there; return this
    thread's identifier. A worker that waits here is not idle, so each of the pool's
    first `size` submissions starts a thread of its own."""
    barrier.wait()
    return threading.get_ident()


def limit_shortfall(
    size: int, task_limit: tuple[str, int | str] | None, running: int
) -> str | None:
    """The startup failure's message when the container's task limit read
    (`process_bound.read_task_limit`) is a number below `size` plus `running`, the
    threads this process already runs: every thread of the pool would then be one
    the limit cannot hold, whatever else the container runs. None otherwise, for a
    limit that was not read or reads `max` among them. `running` is a lower bound on
    what the container runs, so this never refuses a limit the pool's start fits."""
    if task_limit is None:
        return None
    path, value = task_limit
    if value == NO_LIMIT or value >= size + running:
        return None
    return (
        f"the container's process limit is {value} ({path}), below the worker pool's "
        f"{size} threads plus the {running} this process runs; set EXECUTION_PIDS_LIMIT "
        f"to about {size + STARTUP_TASKS} or more"
    )


async def start_worker_pool(
    size: int | None = None, *, task_limit_paths: tuple[str, ...] = TASK_LIMIT_FILES
) -> ThreadPoolExecutor:
    """Start a pool of `size` threads (default `worker_pool_size()`), every one of
    them running before this returns, and install it as the running loop's default
    executor; return it.

    First, a container task limit (read from `task_limit_paths`) too low to hold the
    pool's threads next to this process's own (`limit_shortfall`) raises
    `WorkerPoolStartFailed` before any thread starts. Then `size` blocking items are
    submitted, each waiting at one barrier of `size` parties, so no worker is idle
    until all of them run, and the barrier opens only when `size` distinct threads
    wait at it. A start the process cannot make (a refused thread start, or a barrier
    that does not fill within `START_WAIT_SECONDS`) aborts the barrier, so the threads
    waiting at it end at once, shuts the pool down, its queued items cancelled, and
    raises `WorkerPoolStartFailed` with a fixed message naming the pool's size and
    the cause's class, and for a refused start `EXECUTION_PIDS_LIMIT`; the loop's
    default executor is then left as it was.
    """
    if size is None:
        size = worker_pool_size()
    shortfall = limit_shortfall(size, read_task_limit(task_limit_paths), threading.active_count())
    if shortfall is not None:
        raise WorkerPoolStartFailed(shortfall)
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
        # BrokenBarrierError is a RuntimeError too, so it is told first.
        if isinstance(exc, threading.BrokenBarrierError):
            raise WorkerPoolStartFailed(
                f"the worker pool could not start its {size} threads within "
                f"{START_WAIT_SECONDS:g} seconds ({type(exc).__name__})"
            ) from exc
        if isinstance(exc, RuntimeError):
            raise WorkerPoolStartFailed(
                f"the worker pool could not start its {size} threads "
                f"({type(exc).__name__}): a thread start was refused, most likely by the "
                f"container's process limit; set EXECUTION_PIDS_LIMIT to about "
                f"{size + STARTUP_TASKS} or more"
            ) from exc
        raise
    asyncio.get_running_loop().set_default_executor(pool)
    return pool
