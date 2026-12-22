"""_SyncSlot's lock connection and its hand-off to the background task (issue #2175),
without a database server.

The runs table is the suite's in-memory SQLite one, but `database.engine` is replaced
by an object that says it is Postgres and refuses `connect()`, and
`advisory_lock.dedicated_connection` by a fake that records whether the connection is
open and how its block ended. What Postgres makes of it is
test_ldap_sync_service_live_pg.py's subject.
"""

from __future__ import annotations

import asyncio
import contextlib
import types
from unittest.mock import AsyncMock

import pytest
from app import database
from app.services import ldap_sync_service
from herd_common import advisory_lock

from tests._harness import TestSessionLocal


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
        self.open = False
        self.conn = types.SimpleNamespace(commit=AsyncMock())
        monkeypatch.setattr(database, "engine", self.engine)
        monkeypatch.setattr(database, "AsyncSessionLocal", TestSessionLocal)
        monkeypatch.setattr(advisory_lock, "dedicated_connection", self.dedicated_connection)
        monkeypatch.setattr(advisory_lock, "session_try_lock", self.session_try_lock)
        monkeypatch.setattr(advisory_lock, "session_unlock", self.session_unlock)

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
