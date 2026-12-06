"""The worker pool started whole at startup (issue #1747, CFG-SBX-12).

`ThreadPoolExecutor.submit` queues a work item before it starts the thread for it, so
when a process limit refuses that start the caller gets `RuntimeError` while the item
stays queued and runs later. `worker_pool.start_worker_pool` starts every thread before
the pool is installed as the loop's default executor, so `asyncio.to_thread` never
needs a thread start again.

A refused start is simulated by making `threading.Thread.start` raise RuntimeError
for the threads of the pool under test only (by name prefix), as a thread start the
container's process limit refuses does. Every pool here is small and every blocking
item waits on an event the test sets. Two tests bound time: the failed startup's
threads must end within 5 seconds while the barrier's own wait is 60, and the barrier
timeout test sets that wait to 0.2 seconds while one thread is held on an event.
"""

import asyncio
import inspect
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from app.services import health_scheduler, process_bound, worker_pool
from app.services.worker_pool import (
    WORKER_THREAD_PREFIX,
    WorkerPoolStartFailed,
    limit_shortfall,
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


def _join_all(threads: list[threading.Thread], seconds: float) -> None:
    """Join every thread, all of them within one budget of `seconds`."""
    deadline = time.monotonic() + seconds
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))


async def test_a_pool_that_cannot_start_whole_fails_and_leaves_nothing(monkeypatch, refuse_starts):
    """A refused start during startup: `start_worker_pool` raises
    WorkerPoolStartFailed with the fixed text naming the pool's size, the cause's
    class, and EXECUTION_PIDS_LIMIT; every thread it did start ends at once, and the
    loop's default executor is not the pool. The barrier's own wait is 60 seconds
    here, so the started threads end within the 5 seconds allowed only because the
    failed startup aborts the barrier."""
    monkeypatch.setattr(worker_pool, "START_WAIT_SECONDS", 60.0)
    attempts = refuse_starts(WORKER_THREAD_PREFIX, allow=2)
    with pytest.raises(WorkerPoolStartFailed) as raised:
        await start_worker_pool(size=4, task_limit_paths=())
    assert str(raised.value) == (
        "the worker pool could not start its 4 threads (RuntimeError): a thread start "
        "was refused, most likely by the container's process limit; set "
        "EXECUTION_PIDS_LIMIT to about 14 or more"
    )
    assert type(raised.value.__cause__) is RuntimeError
    # Two starts made and the third refused: two threads were waiting at the barrier.
    assert len(attempts) == 3
    _join_all(_pool_threads(), 5)
    assert _pool_threads() == []
    name = await asyncio.to_thread(lambda: threading.current_thread().name)
    assert not name.startswith(WORKER_THREAD_PREFIX)


async def test_a_pool_whose_threads_are_not_all_running_in_time_fails_with_its_own_text(
    monkeypatch,
):
    """A barrier that does not fill within START_WAIT_SECONDS (one thread held on an
    event the test sets only after the failure) fails the startup with the fixed text
    naming the pool's size, the wait, and BrokenBarrierError, and leaves no thread."""
    monkeypatch.setattr(worker_pool, "START_WAIT_SECONDS", 0.2)
    gate = threading.Event()
    held: list[str] = []
    lock = threading.Lock()
    real_hold = worker_pool._hold

    def hold(barrier: threading.Barrier) -> int:
        with lock:
            late = not held
            held.append(threading.current_thread().name)
        if late:
            gate.wait(30)
        return real_hold(barrier)

    monkeypatch.setattr(worker_pool, "_hold", hold)
    try:
        with pytest.raises(WorkerPoolStartFailed) as raised:
            await start_worker_pool(size=3, task_limit_paths=())
    finally:
        gate.set()
    assert str(raised.value) == (
        "the worker pool could not start its 3 threads within 0.2 seconds (BrokenBarrierError)"
    )
    assert isinstance(raised.value.__cause__, threading.BrokenBarrierError)
    _join_all(_pool_threads(), 5)
    assert _pool_threads() == []


@pytest.mark.parametrize(
    ("task_limit", "running", "refused"),
    [
        (None, 1, False),
        (("/sys/fs/cgroup/pids.max", "max"), 1, False),
        (("/sys/fs/cgroup/pids.max", 33), 1, False),
        (("/sys/fs/cgroup/pids.max", 32), 1, True),
        (("/sys/fs/cgroup/pids.max", 34), 3, True),
        (("/sys/fs/cgroup/pids.max", 35), 3, False),
    ],
)
def test_the_limit_check_refuses_only_a_limit_below_the_pool_and_the_running_threads(
    task_limit, running, refused
):
    """CFG-SBX-12: a limit is refused only when it is a number below the pool's size
    plus the threads already running (32 + `running` here), never at that sum, and
    never when unread or `max`; the text names the limit, where it was read, both
    counts, and EXECUTION_PIDS_LIMIT at the pool's size plus 10."""
    message = limit_shortfall(32, task_limit, running)
    if not refused:
        assert message is None
        return
    path, value = task_limit
    assert message == (
        f"the container's process limit is {value} ({path}), below the worker pool's "
        f"32 threads plus the {running} this process runs; set EXECUTION_PIDS_LIMIT "
        "to about 42 or more"
    )


async def test_a_limit_too_low_for_the_pool_fails_before_any_thread_starts(
    tmp_path, monkeypatch, refuse_starts
):
    """`start_worker_pool` reads the limit from the paths it is given, the first that
    reads as one, and counts this process's running threads: below their sum with the
    pool's size it raises the limit's text and attempts no thread start; at the sum
    the pool starts whole."""
    limit_file = tmp_path / "pids.max"
    limit_file.write_text("6\n")
    paths = (str(tmp_path / "absent"), str(limit_file))
    monkeypatch.setattr(threading, "active_count", lambda: 3)
    attempts = refuse_starts(WORKER_THREAD_PREFIX, allow=100)
    with pytest.raises(WorkerPoolStartFailed) as raised:
        await start_worker_pool(size=4, task_limit_paths=paths)
    assert str(raised.value) == (
        f"the container's process limit is 6 ({limit_file}), below the worker pool's "
        "4 threads plus the 3 this process runs; set EXECUTION_PIDS_LIMIT to about 14 "
        "or more"
    )
    assert attempts == []
    limit_file.write_text("7\n")
    pool = await start_worker_pool(size=4, task_limit_paths=paths)
    try:
        assert len(attempts) == 4
        assert len(_pool_threads()) == 4
    finally:
        pool.shutdown(wait=True)


def test_the_startup_reads_the_container_limit_from_the_cgroup_files():
    """The lifespan calls `start_worker_pool()` with no paths: the default is the
    files the startup line reads (CFG-SBX-11)."""
    default = inspect.signature(start_worker_pool).parameters["task_limit_paths"].default
    assert default is process_bound.TASK_LIMIT_FILES


@pytest.mark.parametrize(
    ("cpus", "size"), [(1, 5), (2, 6), (27, 31), (28, 32), (64, 32), (None, 5)]
)
def test_the_pool_size_is_cpus_plus_4_at_most_32(monkeypatch, cpus, size):
    monkeypatch.setattr(worker_pool.os, "cpu_count", lambda: cpus)
    assert worker_pool_size() == size
    # The health scheduler's startup warning reads the same size.
    assert health_scheduler._default_executor_cap() == size
