"""The bounded shutdown around the capped children (issue #1741, AI-UPLOAD-29).

``capped_child.drain`` waits for child starts still in progress and for the background
reaps of children whose request was cancelled during their start, then kills the group
of every child of the running loop that is not reaped, and warns once when its bound
passes with something pending. The lifespan calls it before it returns.

A start is held open by a stand-in for ``asyncio.create_subprocess_exec`` that waits
on an event before it starts the real child, so "a start in progress" is a state the
test controls rather than a few milliseconds it races. Every wait is bounded with
``asyncio.timeout`` so a regression fails instead of hanging the suite; no bound here
is a performance claim (each is many times the work it covers), except the one that
drain's own bound is a single wall-clock bound, which allows `_BOUND_SLACK_SECONDS`.
"""

import asyncio
import contextlib
import logging
import os
import signal
import subprocess
import sys
import time
from unittest.mock import AsyncMock

import pytest
from app.services import _pdf_child, capped_child
from app.services.capped_child import Outcome, run_capped_child

from tests.test_extractor_pdf import (
    _past_the_start,
    _process_gone,
    _until,
    _wait_gone,
    live_children,
)

pytestmark = pytest.mark.timeout(60)

_LOGGER = "app.services.capped_child"


@pytest.fixture(autouse=True)
def no_child_outlives_the_test():
    """Kill, with its group, any child a test leaves behind (the same net as
    test_extractor_pdf.py's), so a regression fails one test only."""
    before = live_children()
    yield
    for pid in live_children() - before:
        for kill in (os.killpg, os.kill):
            try:
                kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass


def _sleeper(tmp_path) -> str:
    path = tmp_path / "child.py"
    path.write_text("import time\ntime.sleep(600)\n")
    return str(path)


async def _read(script: str, wall: float = 60):
    return await run_capped_child(
        script,
        [],
        b"",
        wall_seconds=wall,
        max_stdout_bytes=1024,
        status_prefix="FAKE-STATUS",
        exit_codes=_pdf_child.EXIT_CODES,
    )


class _HeldStart:
    """Stands in for ``asyncio.create_subprocess_exec`` as capped_child calls it:
    each start waits for ``release`` and then starts the real child, whose pid it
    records."""

    def __init__(self, monkeypatch):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.pids: list[int] = []
        real = asyncio.create_subprocess_exec

        async def held(*args, **kwargs):
            self.entered.set()
            await self.release.wait()
            proc = await real(*args, **kwargs)
            self.pids.append(proc.pid)
            return proc

        monkeypatch.setattr(capped_child.asyncio, "create_subprocess_exec", held)


async def _cancel_during_the_start(script: str, held: _HeldStart) -> None:
    """A read whose request is cancelled while its child's start is held: the read
    returns at once and the start is left to finish (AI-UPLOAD-20)."""
    read = asyncio.ensure_future(_read(script))
    async with asyncio.timeout(10):
        await held.entered.wait()
    read.cancel()
    with pytest.raises(asyncio.CancelledError):
        await read


def _stalled_reap(monkeypatch) -> asyncio.Event:
    """Holds every background reap (``_kill_and_reap``) until the returned event is
    set, then lets it run."""
    reap_may_run = asyncio.Event()
    real_reap = capped_child._kill_and_reap

    async def stalled_reap(proc):
        await reap_may_run.wait()
        await real_reap(proc)

    monkeypatch.setattr(capped_child, "_kill_and_reap", stalled_reap)
    return reap_may_run


def _pending(futures) -> list:
    loop = asyncio.get_running_loop()
    return [f for f in futures if f.get_loop() is loop and not f.done()]


def _tracked_children() -> list:
    loop = asyncio.get_running_loop()
    return [proc for proc, owner in capped_child._CHILDREN.items() if owner is loop]


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == _LOGGER]


async def test_drain_waits_for_a_pending_start_and_its_reap(tmp_path, monkeypatch, caplog):
    """A start in progress at shutdown is waited for; once it ends, its reap is waited
    for too, so the child is killed and reaped before drain returns, nothing is left
    pending, and nothing is logged."""
    caplog.set_level(logging.WARNING, logger=_LOGGER)
    held = _HeldStart(monkeypatch)
    children = live_children()
    await _cancel_during_the_start(_sleeper(tmp_path), held)
    assert len(_pending(capped_child._STARTS)) == 1

    asyncio.get_running_loop().call_later(0.2, held.release.set)
    async with asyncio.timeout(20):
        await capped_child.drain(15)

    (pid,) = held.pids
    assert _process_gone(pid)
    assert live_children() == children
    assert _pending(capped_child._STARTS) == []
    assert _pending(capped_child._BACKGROUND) == []
    assert _tracked_children() == []
    assert _warnings(caplog) == []


async def test_a_start_past_the_bound_is_one_warning_and_a_later_drain_ends_it(
    tmp_path, monkeypatch, caplog
):
    """A start that does not end within the bound: drain returns after the bound with
    one WARNING counting it, and does not wait longer. Released later, the start ends
    and a second drain reaps its child."""
    caplog.set_level(logging.WARNING, logger=_LOGGER)
    held = _HeldStart(monkeypatch)
    children = live_children()
    await _cancel_during_the_start(_sleeper(tmp_path), held)

    start = time.monotonic()
    async with asyncio.timeout(20):
        await capped_child.drain(0.5)
    assert time.monotonic() - start >= 0.5
    assert _warnings(caplog) == [
        "capped child drain: 1 start(s) and 0 reap(s) still pending after 0.5 s"
    ]
    assert held.pids == []

    caplog.clear()
    held.release.set()
    async with asyncio.timeout(20):
        await capped_child.drain(15)
    (pid,) = held.pids
    assert _process_gone(pid)
    assert live_children() == children
    assert _warnings(caplog) == []


async def test_a_reap_past_the_bound_is_one_warning_and_the_child_is_killed(
    tmp_path, monkeypatch, caplog
):
    """The start ended but its reap does not finish within the bound: drain warns
    once, counting the reap, and sends SIGKILL to the child's group itself, so the
    child is dead when drain returns; the reap, let go, then reaps it."""
    caplog.set_level(logging.WARNING, logger=_LOGGER)
    held = _HeldStart(monkeypatch)
    reap_may_run = _stalled_reap(monkeypatch)
    children = live_children()
    await _cancel_during_the_start(_sleeper(tmp_path), held)
    held.release.set()
    async with asyncio.timeout(10):
        await _until(lambda: len(_pending(capped_child._BACKGROUND)) == 1)
    (pid,) = held.pids
    assert not _process_gone(pid)

    async with asyncio.timeout(20):
        await capped_child.drain(0.5)
    assert _warnings(caplog) == [
        "capped child drain: 0 start(s) and 1 reap(s) still pending after 0.5 s"
    ]
    # The kill was sent before drain returned; the kernel ends the child right after.
    assert await _wait_gone(pid)

    reap_may_run.set()
    async with asyncio.timeout(20):
        await _until(lambda: not _pending(capped_child._BACKGROUND))
    assert live_children() == children


# How far past its bound drain may return: the loop's timer and the kill sweep, with
# room for a single core shared with a CPU-bound process. A bound counted again from
# the start of each wait returns a whole second later in the test below.
_BOUND_SLACK_SECONDS = 0.75


async def test_the_bound_is_one_wall_clock_bound_across_the_waits(tmp_path, monkeypatch, caplog):
    """The bound counts from drain's call, not from each wait: a start that ends 1.2 s
    into a 2 s bound, whose reap then stalls, leaves drain 0.8 s more, not another 2 s.
    Drain returns within the bound plus the slack, warns once counting the reap, and
    the child is killed."""
    caplog.set_level(logging.WARNING, logger=_LOGGER)
    held = _HeldStart(monkeypatch)
    reap_may_run = _stalled_reap(monkeypatch)
    children = live_children()
    await _cancel_during_the_start(_sleeper(tmp_path), held)

    bound = 2.0
    asyncio.get_running_loop().call_later(1.2, held.release.set)
    start = time.monotonic()
    async with asyncio.timeout(20):
        await capped_child.drain(bound)
    elapsed = time.monotonic() - start
    assert bound <= elapsed < bound + _BOUND_SLACK_SECONDS
    # The start ended within the bound and its reap was what remained.
    assert _warnings(caplog) == [
        "capped child drain: 0 start(s) and 1 reap(s) still pending after 2 s"
    ]
    (pid,) = held.pids
    assert await _wait_gone(pid)

    reap_may_run.set()
    async with asyncio.timeout(20):
        await _until(lambda: not _pending(capped_child._BACKGROUND))
    assert live_children() == children


async def test_a_start_that_ends_in_the_step_drain_checks_is_killed_and_counted(caplog):
    """A start can end in the very loop step in which drain makes its last check (the
    bound passes in that step): its done-callback, which records the child, has not
    run, so the child is neither a pending start nor a tracked child. Drain still
    counts it as a start in the WARNING and kills its child, which its owner then
    reaps as ended by SIGKILL."""
    caplog.set_level(logging.WARNING, logger=_LOGGER)
    children = live_children()
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(600)", start_new_session=True
    )
    spawn = asyncio.get_running_loop().create_future()
    capped_child._track_start(spawn)
    try:
        # Ended, with its callbacks scheduled but not run: drain(0) checks in this step.
        spawn.set_result(proc)
        async with asyncio.timeout(20):
            await capped_child.drain(0)
        assert _warnings(caplog) == [
            "capped child drain: 1 start(s) and 0 reap(s) still pending after 0 s"
        ]
        # Nothing else signals the child: only drain's kill ends this wait.
        async with asyncio.timeout(10):
            assert await proc.wait() == -signal.SIGKILL
        assert live_children() == children
    finally:
        capped_child._STARTS.discard(spawn)
        capped_child._CHILDREN.pop(proc, None)
        if proc.returncode is None:
            os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()


@pytest.mark.parametrize("end", ["failed", "cancelled"])
async def test_a_start_that_ends_without_a_child_in_that_step_is_not_counted(end, caplog):
    """The same step, for a start that failed or was cancelled: there is no child, so
    drain kills nothing, counts nothing, and logs nothing."""
    caplog.set_level(logging.WARNING, logger=_LOGGER)
    spawn = asyncio.get_running_loop().create_future()
    capped_child._track_start(spawn)
    try:
        if end == "failed":
            spawn.set_exception(OSError(24, "Too many open files"))
        else:
            spawn.cancel()
        async with asyncio.timeout(20):
            await capped_child.drain(0)
        assert _warnings(caplog) == []
    finally:
        capped_child._STARTS.discard(spawn)
        if end == "failed":
            spawn.exception()


_FORKS_A_SLEEPER = (
    "import os, time\n"
    "pid = os.fork()\n"
    "if pid == 0:\n"
    "    time.sleep(600)\n"
    "    os._exit(0)\n"
    "print(pid, flush=True)\n"
    "time.sleep(600)\n"
)


async def test_drain_kills_the_whole_group_of_every_child_of_the_running_loop():
    """Two tracked children of the running loop, each the leader of a group with a
    sleeper it forked: after drain, both leaders are ended by SIGKILL and both
    sleepers are gone. Nothing else signals them here (in a read, the read's own group
    kill after the leader's exit would end a sleeper too, and hide a leader-only
    kill)."""
    procs, grandchildren, tracked = [], [], []
    try:
        for _ in range(2):
            proc = subprocess.Popen(
                [sys.executable, "-c", _FORKS_A_SLEEPER],
                stdout=subprocess.PIPE,
                start_new_session=True,
            )
            procs.append(proc)
            assert proc.stdout is not None
            grandchildren.append(int(proc.stdout.readline()))
            tracked.append(_Tracked(proc.pid, None))
            capped_child._CHILDREN[tracked[-1]] = asyncio.get_running_loop()
        async with asyncio.timeout(20):
            await capped_child.drain(15)
        for proc in procs:
            assert proc.wait(timeout=10) == -signal.SIGKILL
        for pid in grandchildren:
            assert await _wait_gone(pid)
    finally:
        for item in tracked:
            capped_child._CHILDREN.pop(item, None)
        for proc in procs:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            if proc.stdout is not None:
                proc.stdout.close()


async def test_drain_kills_an_in_flight_read(tmp_path, monkeypatch, caplog):
    """A read still running at shutdown (its start ended, its request not cancelled):
    drain has nothing to wait for, kills the child's group at once, and the read ends
    as ended by the kernel, its child reaped."""
    caplog.set_level(logging.WARNING, logger=_LOGGER)
    past = _past_the_start(monkeypatch)
    children = live_children()
    read = asyncio.ensure_future(_read(_sleeper(tmp_path)))
    async with asyncio.timeout(10):
        await past.wait()
    (pid,) = live_children() - children

    async with asyncio.timeout(20):
        await capped_child.drain(15)
        result = await read
    assert result.outcome is Outcome.KILLED
    assert await _wait_gone(pid)
    assert live_children() == children
    assert _tracked_children() == []
    assert _warnings(caplog) == []


async def test_drain_with_nothing_pending_returns_at_once_without_a_warning(caplog):
    """Nothing started, or a start pending under another event loop (a test's earlier
    loop): drain does not wait for it, counts nothing, and logs nothing."""
    caplog.set_level(logging.WARNING, logger=_LOGGER)
    other = asyncio.new_event_loop()
    foreign = other.create_future()
    capped_child._STARTS.add(foreign)
    try:
        start = time.monotonic()
        async with asyncio.timeout(20):
            await capped_child.drain(15)
        assert time.monotonic() - start < 10
    finally:
        capped_child._STARTS.discard(foreign)
        other.close()
    assert _warnings(caplog) == []


class _Tracked:
    """Stands in for a tracked Process: drain reads only ``pid`` and ``returncode``."""

    def __init__(self, pid: int, returncode: int | None):
        self.pid = pid
        self.returncode = returncode


@pytest.mark.parametrize(
    ("owner", "returncode", "killed"),
    [("this", None, True), ("this", 0, False), ("other", None, False)],
    ids=["unreaped-child-of-this-loop", "reaped-child", "child-of-another-loop"],
)
async def test_drain_kills_only_unreaped_children_of_the_running_loop(owner, returncode, killed):
    """A tracked child is killed only when it belongs to the running loop and asyncio
    has not recorded its reap (``returncode`` is None; asyncio's watcher thread, used
    without ``os.pidfd_open``, records it a loop step after the reap): the pid of a
    child whose reap is recorded may name another process by now, and another loop's
    child is not this shutdown's."""
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(600)"], start_new_session=True
    )
    other = asyncio.new_event_loop()
    loop = asyncio.get_running_loop() if owner == "this" else other
    tracked = _Tracked(proc.pid, returncode)
    capped_child._CHILDREN[tracked] = loop
    try:
        async with asyncio.timeout(20):
            await capped_child.drain(15)
        if killed:
            assert proc.wait(timeout=10) == -signal.SIGKILL
        else:
            await asyncio.sleep(0.2)
            assert proc.poll() is None
    finally:
        capped_child._CHILDREN.pop(tracked, None)
        other.close()
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


def _quiet_lifespan(monkeypatch) -> list[asyncio.Task]:
    """The lifespan with no database, documentation corpus, or sweeper work. Returns
    the list the stand-in sweeper adds its own task to once it runs."""
    from app import main

    sweepers: list[asyncio.Task] = []

    async def idle_sweeper(interval_seconds: float) -> None:
        sweepers.append(asyncio.current_task())
        await asyncio.Event().wait()

    monkeypatch.setattr(main, "create_all_and_stamp", AsyncMock())
    monkeypatch.setattr(main, "log_source_summary", lambda: None)
    monkeypatch.setattr(main, "conversation_sweeper_loop", idle_sweeper)
    return sweepers


async def test_the_lifespan_shutdown_drains_a_pending_start(tmp_path, monkeypatch):
    """A request cancelled while its child was starting, just before shutdown: the
    lifespan does not return until the start has ended and its child is reaped."""
    from app import main

    _quiet_lifespan(monkeypatch)
    held = _HeldStart(monkeypatch)
    children = live_children()
    async with asyncio.timeout(30):
        async with main.lifespan(main.app):
            await _cancel_during_the_start(_sleeper(tmp_path), held)
            asyncio.get_running_loop().call_later(0.2, held.release.set)
    (pid,) = held.pids
    assert _process_gone(pid)
    assert live_children() == children
    assert _pending(capped_child._STARTS) == []
    assert _pending(capped_child._BACKGROUND) == []


async def test_the_lifespan_drains_with_the_shutdown_bound_after_the_sweeper_stops(
    monkeypatch,
):
    """The lifespan calls drain once, with SHUTDOWN_DRAIN_SECONDS, after the sweeper
    has stopped; the bound is under compose's default 10 s stop grace period."""
    from app import main

    sweepers = _quiet_lifespan(monkeypatch)
    calls: list[tuple[float, bool]] = []

    async def recording_drain(timeout: float) -> None:
        calls.append((timeout, sweepers[0].done()))

    monkeypatch.setattr(capped_child, "drain", recording_drain)
    async with asyncio.timeout(30):
        async with main.lifespan(main.app):
            async with asyncio.timeout(10):
                await _until(lambda: bool(sweepers))
    assert calls == [(capped_child.SHUTDOWN_DRAIN_SECONDS, True)]
    assert capped_child.SHUTDOWN_DRAIN_SECONDS == 5
