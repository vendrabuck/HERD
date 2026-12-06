"""The worker pool started whole at startup (issue #1747, CFG-SBX-12).

`ThreadPoolExecutor.submit` queues a work item before it starts the thread for it, so
when a process limit refuses that start the caller gets `RuntimeError` while the item
stays queued and runs later. `worker_pool.start_worker_pool` starts every thread before
the pool is installed as the loop's default executor, so `asyncio.to_thread` never
needs a thread start again.

A refused start is simulated by making `threading.Thread.start` raise RuntimeError
for the threads of the pool under test only (by name prefix), as a thread start the
container's process limit refuses does. Every pool here is small and every blocking
item waits on an event the test sets, so nothing waits on a clock.
"""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from app.services import health_scheduler, worker_pool
from app.services.worker_pool import (
    WORKER_THREAD_PREFIX,
    WorkerPoolStartFailed,
    start_worker_pool,
    worker_pool_size,
)

pytestmark = pytest.mark.timeout(60)

LAZY_PREFIX = "herd-test-lazy"


def _pool_threads(prefix: str = WORKER_THREAD_PREFIX) -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith(prefix)]


@pytest.fixture
def refuse_starts(monkeypatch):
    """Call with a name prefix (and optionally how many starts to allow first) to make
    the start of every later thread with that prefix raise RuntimeError; returns the
    list of names whose start was attempted."""
    real_start = threading.Thread.start
    attempts: list[str] = []
    rules: dict[str, list[int]] = {}

    def start(self):
        for prefix, allowed in rules.items():
            if self.name.startswith(prefix):
                attempts.append(self.name)
                if allowed[0] <= 0:
                    raise RuntimeError("can't start new thread")
                allowed[0] -= 1
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", start)

    def refuse(prefix: str, allow: int = 0) -> list[str]:
        rules[prefix] = [allow]
        return attempts

    return refuse


@pytest.fixture
async def started_pool():
    pool = await start_worker_pool(size=3)
    yield pool
    pool.shutdown(wait=True)


async def test_every_thread_runs_before_the_pool_is_installed(started_pool):
    """All `size` threads exist when `start_worker_pool` returns, and the pool is the
    running loop's default executor: `asyncio.to_thread` runs on it."""
    assert len(_pool_threads()) == 3
    name = await asyncio.to_thread(lambda: threading.current_thread().name)
    assert name.startswith(WORKER_THREAD_PREFIX)


async def test_after_startup_the_pool_never_starts_a_thread(started_pool, refuse_starts):
    """With every later start of a pool thread refused, more calls than the pool has
    threads are each accepted, run once, and answer their own caller: none raises,
    none waits on a start, and no start is attempted."""
    attempts = refuse_starts(WORKER_THREAD_PREFIX)
    release = threading.Event()
    ran: list[int] = []

    def call(n: int) -> int:
        release.wait(30)
        ran.append(n)
        return n

    calls = [asyncio.ensure_future(asyncio.to_thread(call, n)) for n in range(5)]
    await asyncio.sleep(0)
    release.set()
    assert await asyncio.gather(*calls) == list(range(5))
    assert sorted(ran) == list(range(5))
    assert attempts == []
    assert len(_pool_threads()) == 3


async def test_at_a_refused_start_no_work_item_is_left_queued(started_pool, refuse_starts):
    """Every thread busy and every start refused: one more call is accepted (it does
    not raise), waits for a worker, and runs exactly once, for the caller that awaits
    it. No item is queued that its caller was told had failed."""
    refuse_starts(WORKER_THREAD_PREFIX)
    release = threading.Event()
    ran: list[str] = []

    def busy() -> str:
        release.wait(30)
        return "busy"

    def extra() -> str:
        ran.append("extra")
        return "extra"

    busy_calls = [asyncio.ensure_future(asyncio.to_thread(busy)) for _ in range(3)]
    await asyncio.sleep(0)
    extra_call = asyncio.ensure_future(asyncio.to_thread(extra))
    await asyncio.sleep(0)
    assert not extra_call.done()
    release.set()
    assert await extra_call == "extra"
    assert await asyncio.gather(*busy_calls) == ["busy"] * 3
    assert ran == ["extra"]


async def test_limit_a_pool_that_grows_on_demand_runs_a_refused_call_later(refuse_starts):
    """Why the pool is started whole: a pool that starts its threads as work arrives
    raises RuntimeError to the caller when the start is refused, and the work item it
    had already queued still runs once a worker is free."""
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix=LAZY_PREFIX)
    release = threading.Event()
    ran: list[str] = []
    try:
        first = pool.submit(release.wait, 30)
        refuse_starts(LAZY_PREFIX)
        with pytest.raises(RuntimeError):
            pool.submit(ran.append, "refused")
        assert ran == []
        release.set()
        first.result(timeout=30)
        pool.submit(lambda: None).result(timeout=30)
        assert ran == ["refused"]
    finally:
        release.set()
        pool.shutdown(wait=True)


async def test_a_pool_that_cannot_start_whole_fails_and_leaves_nothing(refuse_starts):
    """A refused start during startup: `start_worker_pool` raises
    WorkerPoolStartFailed, every thread it did start ends, and the loop's default
    executor is not the pool."""
    refuse_starts(WORKER_THREAD_PREFIX, allow=2)
    with pytest.raises(WorkerPoolStartFailed):
        await start_worker_pool(size=4)
    for thread in _pool_threads():
        thread.join(30)
    assert _pool_threads() == []
    name = await asyncio.to_thread(lambda: threading.current_thread().name)
    assert not name.startswith(WORKER_THREAD_PREFIX)


@pytest.mark.parametrize(
    ("cpus", "size"), [(1, 5), (2, 6), (27, 31), (28, 32), (64, 32), (None, 5)]
)
def test_the_pool_size_is_cpus_plus_4_at_most_32(monkeypatch, cpus, size):
    monkeypatch.setattr(worker_pool.os, "cpu_count", lambda: cpus)
    assert worker_pool_size() == size
    # The health scheduler's startup warning reads the same size.
    assert health_scheduler._default_executor_cap() == size
