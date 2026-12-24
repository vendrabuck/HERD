"""_SyncSlot's lock connection and its hand-off to the background task (issue #2175),
without a database server.

The runs table is the suite's in-memory SQLite one, but `database.engine` is replaced
by an object that says it is Postgres and refuses `connect()`, and
`advisory_lock.dedicated_connection` by a fake that records whether the connection is
open and how its block ended. What Postgres makes of it is
test_ldap_sync_service_live_pg.py's subject.

The second half is the run that asks whether it still holds the lock (issue #2193,
IAM-SERIAL-5): the real run_sync over a fake directory (_sync_directory.py), with the
read answered by the fake lock.

The third part is the last write of a run's row (issue #2255, IAM-RUN-7): what a run does
when that write fails, is never answered, or is cancelled, with the session's commit
replaced. A real connection that dies there is the live suite's subject.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import types
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from app import database
from app.config import settings
from app.models.ldap_sync_run import LdapSyncRun
from app.models.user import Role
from app.services import ldap_service, ldap_sync_service
from herd_common import advisory_lock
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tests._harness import TestSessionLocal, mock_user
from tests._sync_directory import SyncDirectory


class _PooledConnectRefused:
    dialect = types.SimpleNamespace(name="postgresql")

    def connect(self):
        raise AssertionError("the slot took its lock connection from auth's pool")


class _FakeLock:
    """advisory_lock as the slot sees it. `events` is the order things happened in."""

    def __init__(self, monkeypatch) -> None:
        self.engine = _PooledConnectRefused()
        self.events: list[str] = []
        self.engines: list[object] = []
        self.acquired = True
        self.unlock_error: BaseException | None = None
        self.close_error: BaseException | None = None
        self.held = AsyncMock(return_value=True)
        self.open = False
        self.conn = types.SimpleNamespace(commit=AsyncMock())
        monkeypatch.setattr(database, "engine", self.engine)
        monkeypatch.setattr(database, "AsyncSessionLocal", TestSessionLocal)
        monkeypatch.setattr(advisory_lock, "dedicated_connection", self.dedicated_connection)
        monkeypatch.setattr(advisory_lock, "session_try_lock", self.session_try_lock)
        monkeypatch.setattr(advisory_lock, "session_unlock", self.session_unlock)
        monkeypatch.setattr(advisory_lock, "session_lock_held", self.held)

    @contextlib.asynccontextmanager
    async def dedicated_connection(self, engine):
        self.engines.append(engine)
        self.open = True
        try:
            yield self.conn
        except BaseException as exc:
            self.events.append(f"invalidated: {type(exc).__name__}")
            raise
        else:
            if self.close_error is not None:
                self.events.append(f"close failed: {type(self.close_error).__name__}")
                raise self.close_error
            self.events.append("closed")
        finally:
            self.open = False

    async def session_try_lock(self, conn, key):
        assert conn is self.conn and key == "herd_ldap_group_sync"
        self.events.append("try-lock")
        return self.acquired

    async def session_unlock(self, conn, key):
        assert conn is self.conn and key == "herd_ldap_group_sync"
        self.events.append("unlock")
        if self.unlock_error is not None:
            raise self.unlock_error


@pytest.fixture(autouse=True)
def _own_in_process_lock(monkeypatch):
    """A lock of the test's own, so one that is left held fails its own test only."""
    monkeypatch.setattr(ldap_sync_service, "_sync_lock", asyncio.Lock())


@pytest.fixture
def lock(monkeypatch):
    return _FakeLock(monkeypatch)


def _actions(caplog) -> list[str]:
    return [r.action for r in caplog.records if hasattr(r, "action")]


async def _drain() -> None:
    for task in list(ldap_sync_service._background_tasks):
        await asyncio.wait_for(task, timeout=5)


async def test_the_lock_connection_is_a_dedicated_one_on_the_engine_of_the_moment(lock):
    async with ldap_sync_service._SyncSlot() as slot:
        assert slot.lock_conn is lock.conn
        assert lock.open
        lock.conn.commit.assert_awaited_once()
    assert lock.engines == [lock.engine], "database.engine, read when the slot is entered"
    assert lock.events == ["try-lock", "unlock", "closed"]
    assert not ldap_sync_service._sync_lock.locked()


async def test_a_busy_replica_closes_the_connection_without_an_unlock(lock):
    lock.acquired = False
    slot = ldap_sync_service._SyncSlot()
    with pytest.raises(ldap_sync_service.SyncBusyError) as busy:
        async with slot:
            pytest.fail("the slot is held elsewhere")
    assert busy.value.reason == "replica"
    assert slot.lock_conn is None
    assert lock.events == ["try-lock", "closed"]
    assert not ldap_sync_service._sync_lock.locked()


async def test_a_connection_that_cannot_be_opened_frees_the_in_process_lock(lock, monkeypatch):
    @contextlib.asynccontextmanager
    async def refused(_engine):
        raise ConnectionRefusedError("too many clients already")
        yield

    monkeypatch.setattr(advisory_lock, "dedicated_connection", refused)
    with pytest.raises(ConnectionRefusedError):
        async with ldap_sync_service._SyncSlot():
            pytest.fail("no lock connection")
    assert not ldap_sync_service._sync_lock.locked()


@pytest.mark.parametrize("raises", [False, True])
async def test_the_connection_stays_open_across_the_hand_off_and_ends_with_the_task(
    lock, monkeypatch, raises
):
    go_on = asyncio.Event()

    async def execute_run(_db, run):
        await go_on.wait()
        if raises:
            raise RuntimeError("the run failed")
        return run

    monkeypatch.setattr(ldap_sync_service, "execute_run", execute_run)
    await ldap_sync_service.start_background_run("manual")
    try:
        assert lock.open and lock.events == ["try-lock"]
        assert ldap_sync_service._sync_lock.locked()
    finally:
        go_on.set()
    await _drain()
    assert lock.events == ["try-lock", "unlock", "closed"]
    assert not ldap_sync_service._sync_lock.locked()


async def test_a_task_cancelled_as_soon_as_it_exists_still_releases_the_slot(lock):
    """No await between the hand-off and the cancel: the task's first step has to have
    run already for its finally to run at all."""
    await ldap_sync_service.start_background_run("manual")
    (task,) = ldap_sync_service._background_tasks
    task.cancel()
    await asyncio.wait({task}, timeout=5)
    assert task.cancelled()
    assert lock.events == ["try-lock", "unlock", "closed"]
    assert not ldap_sync_service._sync_lock.locked()


async def test_a_task_that_cannot_be_created_leaves_the_slot_to_the_caller(lock, monkeypatch):
    def no_task(_coro, **_kwargs):
        raise RuntimeError("no task")

    with monkeypatch.context() as patched:
        patched.setattr(asyncio, "Task", no_task)
        with pytest.raises(RuntimeError, match="no task"):
            await ldap_sync_service.start_background_run("manual")
    assert lock.events == ["try-lock", "unlock", "closed"]
    assert not ldap_sync_service._sync_lock.locked()


async def test_a_failed_unlock_is_logged_and_unwinds_the_connection(lock, caplog):
    lock.unlock_error = RuntimeError("connection is closed")
    async with ldap_sync_service._SyncSlot():
        pass
    assert lock.events == ["try-lock", "unlock", "invalidated: RuntimeError"]
    assert _actions(caplog) == ["ldap_sync_advisory_unlock_failed"]
    assert not ldap_sync_service._sync_lock.locked()


async def test_a_cancellation_during_the_unlock_is_not_swallowed(lock, caplog):
    lock.unlock_error = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        async with ldap_sync_service._SyncSlot():
            pass
    assert lock.events == ["try-lock", "unlock", "invalidated: CancelledError"]
    assert _actions(caplog) == ["ldap_sync_advisory_unlock_failed"]
    assert not ldap_sync_service._sync_lock.locked()


@pytest.mark.parametrize("error", [OSError("close failed"), asyncio.CancelledError()])
async def test_a_failed_close_is_logged_as_the_close_and_not_as_the_unlock(lock, caplog, error):
    """The unlock went through, so the log says which step failed. A cancellation is
    raised again; any other failure is not."""
    lock.close_error = error
    cancelled = isinstance(error, asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError) if cancelled else contextlib.nullcontext():
        async with ldap_sync_service._SyncSlot():
            pass
    assert lock.events == ["try-lock", "unlock", f"close failed: {type(error).__name__}"]
    assert _actions(caplog) == ["ldap_sync_lock_connection_close_failed"]
    assert not ldap_sync_service._sync_lock.locked()


# ---------------------------------------------------------------------------
# A run asks whether it still holds the lock (issue #2193, IAM-SERIAL-5).
# ---------------------------------------------------------------------------

LOST_TEXT = (
    "stopped early: the run lost its database lock; changes already made are kept, "
    "and the next run does the rest"
)
SECRET = "password=hunter2 at 10.0.0.9"


class _Timeline:
    """What a run did, in order: "ask" for each held read, and each directory call.
    The ask at index `lose_at` is answered by `answer`."""

    def __init__(self, lock: _FakeLock, directory: SyncDirectory) -> None:
        self.events: list[str] = []
        self.lose_at: int | None = None
        self.answer = None
        directory.during = self._directory_call
        lock.held.side_effect = self._held

    async def _directory_call(self, name: str) -> None:
        self.events.append(name)

    async def _held(self, conn, key) -> bool:
        assert key == "herd_ldap_group_sync"
        position = self.events.count("ask")
        self.events.append("ask")
        if position == self.lose_at:
            return await self.answer()
        return True


@pytest.fixture
def directory(lock, monkeypatch):
    return SyncDirectory(monkeypatch, TestSessionLocal)


@pytest.fixture
def timeline(lock, directory):
    return _Timeline(lock, directory)


async def _run() -> LdapSyncRun:
    async with TestSessionLocal() as db:
        run = await ldap_sync_service.run_sync(db)
    async with TestSessionLocal() as db:
        stored = (await db.execute(select(LdapSyncRun))).scalars().all()
    assert [row.id for row in stored] == [run.id]
    return stored[0]


def _run_log(caplog, action: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "action", None) == action]


@pytest.mark.parametrize("mapped", [0, 1, 3])
async def test_a_run_asks_before_each_mapping_before_the_sweep_and_before_its_writes(
    lock, directory, timeline, mapped
):
    await directory.seed(mapped)
    run = await _run()
    each_mapping = [event for i in range(mapped) for event in ("ask", f"group{i}")]
    assert timeline.events == [*each_mapping, "ask", "listing", "ask"]
    assert all(call.args[0] is lock.conn for call in lock.held.await_args_list)
    assert (run.status, run.error, run.members_added) == ("success", None, mapped)
    await directory.assert_rows(synced=mapped, swept=True)


async def test_a_run_with_the_sweep_off_asks_before_each_mapping_only(
    directory, timeline, monkeypatch
):
    monkeypatch.setattr(settings, "ldap_sync_deactivation_enabled", False)
    await directory.seed(2)
    run = await _run()
    assert timeline.events == ["ask", "group0", "ask", "group1"]
    assert run.status == "success"
    await directory.assert_rows(synced=2, swept=False)


async def test_a_sweep_with_nothing_to_write_does_not_ask_a_second_time(directory, timeline):
    await directory.seed(1)
    async with TestSessionLocal() as db:
        await ldap_sync_service.run_sync(db)
    timeline.events.clear()
    async with TestSessionLocal() as db:
        run = await ldap_sync_service.run_sync(db)
    assert timeline.events == ["ask", "group0", "ask", "listing"]
    assert (run.status, run.users_deactivated, run.users_reactivated) == ("success", 0, 0)


async def _not_held() -> bool:
    return False


async def _raises() -> bool:
    raise ConnectionError(SECRET)


async def _never_answers() -> bool:
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


LOSSES = pytest.mark.parametrize(
    ("answer", "error_class"),
    [(_not_held, None), (_raises, "ConnectionError"), (_never_answers, "TimeoutError")],
    ids=["not-held", "raises", "never-answers"],
)


@LOSSES
@pytest.mark.parametrize(
    ("lose_at", "step", "synced", "calls"),
    [
        (0, "mapping", 0, []),
        (1, "mapping", 1, ["group0"]),
        (2, "sweep", 2, ["group0", "group1"]),
        (3, "sweep_writes", 2, ["group0", "group1", "listing"]),
    ],
    ids=["first-mapping", "second-mapping", "sweep", "sweep-writes"],
)
async def test_a_run_that_lost_its_lock_stops_before_its_next_write(
    lock,
    directory,
    timeline,
    monkeypatch,
    caplog,
    answer,
    error_class,
    lose_at,
    step,
    synced,
    calls,
):
    """The outer timeout only stops a hang: without the bound the read never ends."""
    assert ldap_sync_service.LOCK_HELD_READ_DEADLINE_SECONDS == 5
    if answer is _never_answers:
        monkeypatch.setattr(ldap_sync_service, "LOCK_HELD_READ_DEADLINE_SECONDS", 0.05)
    await directory.seed(2)
    timeline.lose_at, timeline.answer = lose_at, answer
    with caplog.at_level(logging.INFO, logger=ldap_sync_service.__name__):
        async with asyncio.timeout(30):
            run = await _run()

    assert timeline.events[-1] == "ask" and directory.calls == calls
    await directory.assert_rows(synced=synced, swept=False)
    assert (run.status, run.error) == ("failed", LOST_TEXT)
    assert run.finished_at is not None
    assert (run.members_added, run.users_deactivated, run.users_reactivated) == (synced, 0, 0)
    assert run.detail == {}
    (record,) = _run_log(caplog, "ldap_sync_run_lock_lost")
    assert (record.levelname, record.run_id, record.step, record.error_class) == (
        "WARNING",
        str(run.id),
        step,
        error_class,
    )
    assert record.exc_info is None
    assert _run_log(caplog, "ldap_sync_run_failed") == []
    assert "hunter2" not in caplog.text
    assert lock.events == ["try-lock", "unlock", "closed"]
    assert not ldap_sync_service._sync_lock.locked()


@pytest.mark.parametrize(
    ("stopped_by", "rollback_error", "error", "action"),
    [
        (None, ConnectionError(SECRET), LOST_TEXT, "ldap_sync_run_lock_lost"),
        (None, asyncio.CancelledError(), LOST_TEXT, "ldap_sync_run_lock_lost"),
        (
            RuntimeError("client bug"),
            ConnectionError(SECRET),
            "client bug",
            "ldap_sync_run_failed",
        ),
        (
            asyncio.CancelledError(),
            ConnectionError(SECRET),
            "cancelled during service shutdown",
            None,
        ),
    ],
    ids=["lost-lock", "lost-lock-cancelled-in-the-rollback", "exception", "cancellation"],
)
async def test_a_rollback_that_raises_does_not_hide_why_the_run_stopped(
    lock, directory, timeline, monkeypatch, caplog, stopped_by, rollback_error, error, action
):
    """The run's own connection can be gone too, as after a Postgres restart. The
    rollback here does what SQLAlchemy's does then: it resets the session and raises
    the driver's error. A cancellation, before or during the rollback, still reaches
    the caller."""
    real, rolled_back = AsyncSession.rollback, []

    async def rollback(session):
        await real(session)
        rolled_back.append(session)
        raise rollback_error

    async def stop(name):
        if name == "group1":
            raise stopped_by

    await directory.seed(2)
    if stopped_by is None:
        timeline.lose_at, timeline.answer = 1, _not_held
    else:
        directory.during = stop
    monkeypatch.setattr(AsyncSession, "rollback", rollback)
    cancelled = any(isinstance(e, asyncio.CancelledError) for e in (stopped_by, rollback_error))
    with pytest.raises(asyncio.CancelledError) if cancelled else contextlib.nullcontext():
        async with TestSessionLocal() as db:
            await ldap_sync_service.run_sync(db)

    assert len(rolled_back) == 1
    async with TestSessionLocal() as db:
        (run,) = (await db.execute(select(LdapSyncRun))).scalars()
    assert (run.status, run.error, run.members_added) == ("failed", error, 1)
    assert run.finished_at is not None
    stops = {"ldap_sync_run_lock_lost", "ldap_sync_run_failed"}
    assert [a for a in _actions(caplog) if a in stops] == ([action] if action else [])
    await directory.assert_rows(synced=1, swept=False)
    assert lock.events == ["try-lock", "unlock", "closed"]
    assert not ldap_sync_service._sync_lock.locked()


async def test_a_lost_lock_outranks_a_tripped_breaker(directory, timeline, monkeypatch):
    """The breaker still lets reactivations through, so there is a write to stop."""
    monkeypatch.setattr(settings, "ldap_sync_deactivation_max_percent", 0)
    monkeypatch.setattr(settings, "ldap_sync_deactivation_min_count", 0)
    await directory.seed(0)
    timeline.lose_at, timeline.answer = 1, _not_held
    run = await _run()
    assert timeline.events == ["ask", "listing", "ask"]
    assert (run.status, run.error) == ("failed", LOST_TEXT)
    assert [note["reason"] for note in run.detail["sweep"]] == ["breaker_tripped"]
    await directory.assert_rows(synced=0, swept=False)


async def test_sync_now_stops_the_same_way_and_the_next_run_does_the_rest(
    lock, directory, timeline
):
    await directory.seed(2)
    timeline.lose_at, timeline.answer = 1, _raises
    first = await ldap_sync_service.start_background_run("manual")
    await _drain()
    await directory.assert_rows(synced=1, swept=False)
    second = await ldap_sync_service.start_background_run("manual")
    await _drain()
    await directory.assert_rows(synced=2, swept=True)
    async with TestSessionLocal() as db:
        rows = {run.id: run for run in (await db.execute(select(LdapSyncRun))).scalars()}
    assert (rows[first].status, rows[first].error) == ("failed", LOST_TEXT)
    assert (rows[second].status, rows[second].error) == ("success", None)


async def test_a_slow_read_that_answers_within_the_bound_does_not_stop_the_run(directory, timeline):
    async def slow() -> bool:
        await asyncio.sleep(0.1)
        return True

    await directory.seed(2)
    timeline.lose_at, timeline.answer = 1, slow
    run = await _run()
    assert (run.status, run.error) == ("success", None)
    await directory.assert_rows(synced=2, swept=True)


async def test_a_cancellation_during_the_held_read_stays_a_cancellation(
    lock, directory, timeline, caplog
):
    asking = asyncio.Event()

    async def wait_forever() -> bool:
        asking.set()
        return await _never_answers()

    await directory.seed(2)
    timeline.lose_at, timeline.answer = 1, wait_forever
    task = asyncio.create_task(_run())
    async with asyncio.timeout(30):
        await asking.wait()
    task.cancel()
    await asyncio.wait({task}, timeout=30)
    assert task.cancelled()
    async with TestSessionLocal() as db:
        (run,) = (await db.execute(select(LdapSyncRun))).scalars()
    assert (run.status, run.error) == ("failed", "cancelled during service shutdown")
    assert run.members_added == 1
    assert _run_log(caplog, "ldap_sync_run_lock_lost") == []
    assert lock.events == ["try-lock", "unlock", "closed"]
    assert not ldap_sync_service._sync_lock.locked()


async def test_a_run_without_a_lock_connection_asks_nothing(lock, directory, monkeypatch):
    """SQLite: the slot has only its in-process half, which cannot be lost."""
    sqlite = types.SimpleNamespace(dialect=types.SimpleNamespace(name="sqlite"))
    monkeypatch.setattr(database, "engine", sqlite)
    lock.held.return_value = False
    await directory.seed(2)
    run = await _run()
    assert (run.status, run.error) == ("success", None)
    await directory.assert_rows(synced=2, swept=True)
    lock.held.assert_not_awaited()
    assert lock.events == []


async def test_the_slot_a_run_asks_is_cleared_with_the_in_process_lock(lock):
    """So a later execute_run outside any slot does not ask a slot that is gone."""
    assert ldap_sync_service._current_slot is None
    async with ldap_sync_service._SyncSlot() as slot:
        assert ldap_sync_service._current_slot is slot
        with pytest.raises(ldap_sync_service.SyncBusyError):
            async with ldap_sync_service._SyncSlot():
                pytest.fail("the slot is held here")
        assert ldap_sync_service._current_slot is slot, "a refused slot replaces nothing"
        lock.unlock_error = RuntimeError("connection is closed")
    assert ldap_sync_service._current_slot is None


# ---------------------------------------------------------------------------
# A run keeps its outcome when its last write fails (issue #2255, IAM-RUN-7).
# ---------------------------------------------------------------------------


class _LastWrite:
    """The commits after the run is over. `answers` are what the first ones do instead of
    committing: an exception to raise, or a coroutine function to await. `commits` counts
    them. `gives_up_after(n, error)`: every try fails and the n-th is the last, since the
    pause after it would end past the window; no clock decides how many there are."""

    def __init__(self, monkeypatch) -> None:
        self.answers: list = []
        self.commits = 0
        self.over = False
        self.at_the_end = None
        real_commit = AsyncSession.commit
        real_sweep = ldap_sync_service._run_deactivation_sweep

        async def sweep(*args, **kwargs):
            await real_sweep(*args, **kwargs)
            if self.at_the_end is not None:
                await self.at_the_end()
            self.over = True

        async def commit(session):
            if not self.over:
                return await real_commit(session)
            self.commits += 1
            if not self.answers:
                return await real_commit(session)
            answer = self.answers.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            await answer(session, real_commit)

        self._monkeypatch = monkeypatch
        monkeypatch.setattr(ldap_sync_service, "_run_deactivation_sweep", sweep)
        monkeypatch.setattr(AsyncSession, "commit", commit)

    def gives_up_after(self, tries: int, error: Exception) -> None:
        async def last_try(_session, _commit):
            self._monkeypatch.setattr(ldap_sync_service, "OUTCOME_PAUSE_SECONDS", 3600)
            raise error

        self.answers += [error] * (tries - 1) + [last_try, AssertionError("one try too many")]


@pytest.fixture
def last_write(directory, timeline, monkeypatch):
    monkeypatch.setattr(ldap_sync_service, "OUTCOME_PAUSE_SECONDS", 0.01)
    return _LastWrite(monkeypatch)


async def _stored() -> LdapSyncRun:
    async with TestSessionLocal() as db:
        (run,) = (await db.execute(select(LdapSyncRun))).scalars()
    return run


OUTCOMES = {
    "success": (None, 2, 1, 1),
    "partial": (None, 1, 1, 1),
    "aborted": ("LDAP deactivation sweep aborted", 2, 0, 1),
}


def _ends(outcome: str, directory, monkeypatch) -> None:
    if outcome == "partial":

        async def during(name):
            if name == "group1":
                raise ldap_service.LdapUnavailableError("down")

        directory.during = during
        directory.listed.add("member1@company.local")
    if outcome == "aborted":
        monkeypatch.setattr(settings, "ldap_sync_deactivation_max_percent", 0)
        monkeypatch.setattr(settings, "ldap_sync_deactivation_min_count", 0)


def _assert_outcome(run: LdapSyncRun, outcome: str) -> None:
    error, added, deactivated, reactivated = OUTCOMES[outcome]
    assert run.status == outcome
    assert run.error is None if error is None else run.error.startswith(error)
    assert (run.members_added, run.users_deactivated, run.users_reactivated) == (
        added,
        deactivated,
        reactivated,
    )
    assert run.finished_at is not None
    assert ("skipped_groups" in run.detail, "sweep" in run.detail) == (
        outcome == "partial",
        outcome == "aborted",
    )


def _assert_logged(record: logging.LogRecord, run: LdapSyncRun, outcome: str) -> None:
    _, added, deactivated, reactivated = OUTCOMES[outcome]
    assert (record.run_id, record.status) == (str(run.id), outcome)
    assert (record.members_added, record.users_deactivated, record.users_reactivated) == (
        added,
        deactivated,
        reactivated,
    )
    assert (record.users_provisioned, record.members_removed, record.members_skipped) == (0, 0, 0)


@pytest.mark.parametrize("outcome", OUTCOMES)
async def test_a_last_write_that_fails_once_is_written_again(
    outcome, lock, directory, last_write, monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger=ldap_sync_service.__name__)
    await directory.seed(2)
    _ends(outcome, directory, monkeypatch)
    last_write.answers = [ConnectionError(SECRET)]
    async with TestSessionLocal() as db:
        returned = await ldap_sync_service.run_sync(db)
    run = await _stored()
    _assert_outcome(run, outcome)
    # The object the caller gets back is loaded, though a rollback expired it.
    _assert_outcome(returned, outcome)
    assert (returned.id, returned.trigger, returned.started_at) == (
        run.id,
        run.trigger,
        run.started_at,
    )
    assert last_write.commits == 2
    (finished,) = _run_log(caplog, "ldap_sync_run_finished")
    _assert_logged(finished, run, outcome)
    (retry,) = _run_log(caplog, "ldap_sync_run_outcome_retry")
    assert (retry.levelname, retry.run_id, retry.tries, retry.error_class) == (
        "WARNING",
        str(run.id),
        1,
        "ConnectionError",
    )
    assert "hunter2" not in caplog.text
    assert lock.events == ["try-lock", "unlock", "closed"]


@pytest.mark.parametrize("outcome", OUTCOMES)
async def test_a_last_write_that_keeps_failing_leaves_the_outcome_in_the_log(
    outcome, lock, directory, last_write, monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger=ldap_sync_service.__name__)
    await directory.seed(2)
    _ends(outcome, directory, monkeypatch)
    last_write.gives_up_after(4, ConnectionError("gone"))
    with pytest.raises(ConnectionError, match="gone"):
        async with asyncio.timeout(30):
            async with TestSessionLocal() as db:
                await ldap_sync_service.run_sync(db)
    run = await _stored()
    assert (run.status, run.finished_at, run.members_added, run.detail) == ("running", None, 0, {})
    (finished,) = _run_log(caplog, "ldap_sync_run_finished")
    _assert_logged(finished, run, outcome)
    (failed,) = _run_log(caplog, "ldap_sync_run_finalize_commit_failed")
    _assert_logged(failed, run, outcome)
    assert failed.levelname == "ERROR" and failed.exc_info is not None
    assert failed.tries == last_write.commits == 4
    assert lock.events == ["try-lock", "unlock", "closed"]
    assert not ldap_sync_service._sync_lock.locked()


async def test_the_second_try_comes_at_once_and_no_later_one_is_put_past_the_window(
    directory, last_write, monkeypatch, caplog
):
    """With a pause longer than the window there are two tries and no wait."""
    monkeypatch.setattr(ldap_sync_service, "OUTCOME_PAUSE_SECONDS", 3600)
    await directory.seed(1)
    last_write.answers = [ConnectionError("gone")] * 3
    with pytest.raises(ConnectionError):
        async with asyncio.timeout(30):
            async with TestSessionLocal() as db:
                await ldap_sync_service.run_sync(db)
    assert last_write.commits == 2
    (failed,) = _run_log(caplog, "ldap_sync_run_finalize_commit_failed")
    assert failed.tries == 2


async def test_a_last_write_that_is_never_answered_is_given_up_and_written_again(
    directory, last_write, monkeypatch, caplog
):
    assert (
        ldap_sync_service.OUTCOME_TRY_SECONDS,
        ldap_sync_service.OUTCOME_WINDOW_SECONDS,
    ) == (5, 10)

    async def no_answer(_session, _commit) -> None:
        monkeypatch.setattr(ldap_sync_service, "OUTCOME_TRY_SECONDS", 5)  # for the next
        await asyncio.Event().wait()

    monkeypatch.setattr(ldap_sync_service, "OUTCOME_TRY_SECONDS", 0.5)
    await directory.seed(2)
    last_write.answers = [no_answer]
    async with asyncio.timeout(30):
        run = await _run()
    _assert_outcome(run, "success")
    (retry,) = _run_log(caplog, "ldap_sync_run_outcome_retry")
    assert retry.error_class == "TimeoutError"


async def test_a_commit_that_landed_without_an_answer_counts_as_written(
    directory, last_write, caplog
):
    """The second try finds the row ended by the first, with the same finished_at."""

    async def lands_unanswered(session, commit):
        await commit(session)
        raise ConnectionError("no answer")

    await directory.seed(2)
    last_write.answers = [lands_unanswered]
    run = await _run()
    _assert_outcome(run, "success")
    assert last_write.commits == 2
    assert _run_log(caplog, "ldap_sync_run_already_ended") == []


@pytest.mark.parametrize("tries_before", [0, 1])
async def test_a_cancellation_during_the_last_write_reaches_the_caller_and_costs_no_outcome(
    lock, directory, last_write, caplog, tries_before
):
    writing = asyncio.Event()

    async def cancelled_here(_session, _commit):
        writing.set()
        await asyncio.Event().wait()

    await directory.seed(2)
    last_write.answers = [ConnectionError("gone")] * tries_before + [cancelled_here]
    task = asyncio.create_task(_run())
    async with asyncio.timeout(30):
        await writing.wait()
    task.cancel()
    await asyncio.wait({task}, timeout=30)
    assert task.cancelled()
    run = await _stored()
    _assert_outcome(run, "success")
    assert last_write.commits == tries_before + 2
    assert lock.events == ["try-lock", "unlock", "closed"]
    assert not ldap_sync_service._sync_lock.locked()


async def test_a_cancellation_wins_over_a_last_write_that_never_goes_through(
    lock, directory, last_write, caplog
):
    """main.py's shutdown waits for a CancelledError, so the write's own failure must not
    take its place."""
    await directory.seed(1)
    last_write.answers = [asyncio.CancelledError()]
    last_write.gives_up_after(3, ConnectionError("gone"))
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(30):
            await _run()
    assert (await _stored()).status == "running"
    (failed,) = _run_log(caplog, "ldap_sync_run_finalize_commit_failed")
    assert (failed.status, failed.tries) == ("success", 4)
    assert lock.events == ["try-lock", "unlock", "closed"]


@pytest.mark.parametrize("stopped_by", ["lost-lock", "exception"])
async def test_a_cancellation_in_a_rollback_wins_over_a_last_write_that_fails(
    directory, timeline, last_write, monkeypatch, caplog, stopped_by
):
    """The run stopped by a lost lock or an exception is cancelled in its rollback, and
    then no write goes through: the caller still sees the cancellation."""
    real_rollback, rollbacks = AsyncSession.rollback, []

    async def rollback(session):
        await real_rollback(session)
        rollbacks.append(session)
        last_write.over = True
        if len(rollbacks) == 1:
            raise asyncio.CancelledError

    async def client_bug(*_args, **_kwargs):
        raise RuntimeError("client bug")

    await directory.seed(1)
    if stopped_by == "lost-lock":
        timeline.lose_at, timeline.answer = 0, _not_held
    else:
        monkeypatch.setattr(ldap_sync_service, "_reconcile_mapping", client_bug)
    last_write.gives_up_after(2, ConnectionError("gone"))
    monkeypatch.setattr(AsyncSession, "rollback", rollback)
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(30):
            await _run()
    (failed,) = _run_log(caplog, "ldap_sync_run_finalize_commit_failed")
    assert (failed.status, failed.tries) == ("failed", 2)


async def test_a_cancellation_in_the_rollback_between_two_tries_reaches_the_caller(
    directory, last_write, monkeypatch
):
    """Swallowed, it would let the interval loop go on while the shutdown waits for it."""
    real_rollback, rollbacks = AsyncSession.rollback, []

    async def rollback(session):
        await real_rollback(session)
        if last_write.over and not rollbacks:
            rollbacks.append(session)
            raise asyncio.CancelledError

    await directory.seed(2)
    last_write.answers = [ConnectionError("gone")]
    monkeypatch.setattr(AsyncSession, "rollback", rollback)
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(30):
            await _run()
    assert last_write.commits == 2 and len(rollbacks) == 1
    _assert_outcome(await _stored(), "success")


async def test_a_try_does_not_go_on_past_the_window(directory, last_write, monkeypatch, caplog):
    async def no_answer(_session, _commit) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(ldap_sync_service, "OUTCOME_TRY_SECONDS", 3600)
    monkeypatch.setattr(ldap_sync_service, "OUTCOME_WINDOW_SECONDS", 0.2)
    await directory.seed(1)
    last_write.answers = [no_answer, AssertionError("one try too many")]
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(30):
            await _run()
    (failed,) = _run_log(caplog, "ldap_sync_run_finalize_commit_failed")
    # The window ended the try. Ended by the 30 seconds above it would be a cancellation.
    assert (failed.tries, failed.exc_info[0]) == (1, TimeoutError)


def test_the_idle_bound_leaves_a_later_try_time_to_write_the_row():
    """The lock a dropped first try left behind is gone, at the latest, the idle bound
    after that try was given up, and that is inside the window with a second to spare."""
    s = ldap_sync_service
    assert 0 < s.OUTCOME_IDLE_SECONDS
    assert s.OUTCOME_TRY_SECONDS + s.OUTCOME_IDLE_SECONDS + 1 <= s.OUTCOME_WINDOW_SECONDS


async def test_every_try_bounds_its_idle_time_on_postgres_before_it_writes(
    directory, last_write, monkeypatch
):
    """On the run's own session, the first try and the next one: the statement is only
    sent to Postgres, so the rest of this file (SQLite would refuse it) shows it is not
    sent to another database. What it does there is the live suite's subject."""
    real_execute, sent = AsyncSession.execute, []

    async def execute(session, statement, *args, **kwargs):
        if not last_write.over:
            return await real_execute(session, statement, *args, **kwargs)
        sent.append((session, str(statement).split(" SET ")[0], last_write.commits))
        if str(statement).startswith("SET LOCAL"):
            return None
        return await real_execute(session, statement, *args, **kwargs)

    await directory.seed(2)
    last_write.answers = [ConnectionError("gone")]
    async with TestSessionLocal() as db:
        run = await ldap_sync_service.create_run(db, "manual")
        monkeypatch.setattr(AsyncSession, "execute", execute)
        monkeypatch.setattr(advisory_lock, "is_postgres_dialect", lambda _name: True)
        await ldap_sync_service.execute_run(db, run)
        bound = "SET LOCAL idle_in_transaction_session_timeout = '3000ms'"
        assert sent == [
            (db, bound, 0),
            (db, "UPDATE ldap_sync_runs", 0),
            (db, bound, 1),
            (db, "UPDATE ldap_sync_runs", 1),
        ]
    _assert_outcome(await _stored(), "success")


@pytest.mark.parametrize(
    "character", ["\x00", "\ud800", "\udfff"], ids=["nul", "first-surrogate", "last-surrogate"]
)
async def test_an_error_text_no_column_takes_is_stored_with_its_escape(directory, character):
    """Those characters and no other: the rest of the text, the ones beside them in the
    code's ranges and a line break included, is stored as it is."""
    kept = "caf\u00e9 \x01\n\ud7ff\ue000 text"

    async def during(_name):
        raise RuntimeError(f"bad {character}{character} {kept}")

    await directory.seed(1)
    directory.during = during
    run = await _run()
    escape = f"\\u{ord(character):04x}"
    assert (run.status, run.error) == ("failed", f"bad {escape}{escape} {kept}")


async def test_a_rollback_that_is_never_answered_is_given_up(
    directory, timeline, monkeypatch, caplog
):
    monkeypatch.setattr(ldap_sync_service, "OUTCOME_TRY_SECONDS", 0.5)
    real_rollback, rollbacks = AsyncSession.rollback, []

    async def rollback(session):
        await real_rollback(session)
        rollbacks.append(session)
        if len(rollbacks) == 1:
            monkeypatch.setattr(ldap_sync_service, "OUTCOME_TRY_SECONDS", 5)  # for the write
            await asyncio.Event().wait()

    await directory.seed(1)
    timeline.lose_at, timeline.answer = 0, _not_held
    monkeypatch.setattr(AsyncSession, "rollback", rollback)
    async with asyncio.timeout(30):
        run = await _run()
    assert (run.status, run.error) == ("failed", LOST_TEXT)


@pytest.mark.parametrize("ends", ["success", "failed"])
async def test_a_row_the_reaper_has_ended_is_not_changed(directory, last_write, caplog, ends):
    """Also when the run itself ended `failed`, the status the reaper writes: so ends a run
    that lost its lock, the one another replica's reap can reach."""
    caplog.set_level(logging.INFO, logger=ldap_sync_service.__name__)

    async def reaped():
        async with TestSessionLocal() as db:
            await db.execute(
                update(LdapSyncRun).values(
                    started_at=datetime.now(timezone.utc) - timedelta(days=30)
                )
            )
            assert await ldap_sync_service.reap_stale_running_runs(db) == 1
        if ends == "failed":
            raise RuntimeError("client bug")

    await directory.seed(2)
    last_write.at_the_end = reaped
    async with TestSessionLocal() as db:
        returned = await ldap_sync_service.run_sync(db)
    run = await _stored()
    for row in (run, returned):
        assert (row.status, row.error) == ("failed", ldap_sync_service.STALE_RUN_ERROR)
        assert (row.members_added, row.detail) == (0, {})
    (ended,) = _run_log(caplog, "ldap_sync_run_already_ended")
    assert (ended.levelname, ended.row_status) == ("WARNING", "failed")
    (finished,) = _run_log(caplog, "ldap_sync_run_finished")
    for record in (ended, finished):
        assert (record.run_id, record.status) == (str(run.id), ends)
        assert (record.members_added, record.users_deactivated) == (2, 1)
        assert (record.users_reactivated, record.users_provisioned) == (1, 0)
        assert (record.members_removed, record.members_skipped) == (0, 0)
        assert not hasattr(record, "error"), "its text is on the row or in the run's own line"


@pytest.mark.parametrize("fails", [0, 1])
async def test_a_runs_last_write_changes_no_other_runs_row(directory, last_write, fails):
    """Another replica's run that is still running, and one that has ended."""
    ended_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    async with TestSessionLocal() as db:
        db.add(LdapSyncRun(trigger="interval", status="running", members_added=7))
        db.add(LdapSyncRun(trigger="interval", status="aborted", finished_at=ended_at))
        await db.commit()

    async def others() -> list[tuple]:
        async with TestSessionLocal() as db:
            rows = await db.execute(
                select(LdapSyncRun.__table__)
                .where(LdapSyncRun.trigger == "interval")
                .order_by(LdapSyncRun.status)
            )
            return [tuple(row) for row in rows]

    before = await others()
    await directory.seed(2)
    last_write.answers = [ConnectionError("gone")] * fails
    async with TestSessionLocal() as db:
        run = await ldap_sync_service.run_sync(db)
    _assert_outcome(run, "success")
    assert last_write.commits == fails + 1
    assert await others() == before and len(before) == 2


async def test_a_row_that_is_gone_is_said_to_be_missing(directory, last_write, caplog):
    async def deleted():
        async with TestSessionLocal() as db:
            await db.execute(delete(LdapSyncRun))
            await db.commit()

    await directory.seed(1)
    last_write.at_the_end = deleted
    async with TestSessionLocal() as db:
        await ldap_sync_service.run_sync(db)
    (ended,) = _run_log(caplog, "ldap_sync_run_already_ended")
    assert (ended.row_status, ended.status) == ("missing", "success")


async def test_sync_now_through_the_routes_shows_the_outcome_of_a_retried_write(
    directory, last_write, make_client, monkeypatch
):
    """POST /admin/ldap-sync/run and GET /admin/ldap-sync/runs/{id}, the reads of the
    LDAP Sync page: the run is not left `running` there."""
    monkeypatch.setattr(settings, "auth_method", "ldap")
    await directory.seed(2)
    last_write.answers = [ConnectionError("gone")]
    async with make_client(mock_user(Role.ADMIN, username="admin")) as client:
        started = await client.post("/admin/ldap-sync/run")
        assert started.status_code == 202, started.text
        await _drain()
        shown = await client.get(f"/admin/ldap-sync/runs/{started.json()['run_id']}")
    run = shown.json()
    assert last_write.commits == 2
    assert (run["status"], run["error"], run["members_added"], run["users_deactivated"]) == (
        "success",
        None,
        2,
        1,
    )
    assert run["finished_at"] is not None
