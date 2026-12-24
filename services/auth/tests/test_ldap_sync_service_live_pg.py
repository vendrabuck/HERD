"""Real-Postgres coverage for the LDAP sync's run slot (_SyncSlot): the
cross-replica advisory lock (ADR 0011 phase 3/5, issue #572), the connection
it is held on (issue #2175), the run that stops when that connection is lost
(issue #2193), and the run that keeps its outcome when its own connection is lost at its
end (issue #2255, IAM-RUN-7).

The other _SyncSlot tests run on an in-memory SQLite engine, where
herd_common.advisory_lock.is_postgres_dialect skips the whole Postgres block of
_SyncSlot.__aenter__, or against a fake lock connection
(test_ldap_sync_slot_lock.py). Here the block runs for real, by monkeypatching
app.database's module-level `engine` (and, for the tests that run a sync,
`AsyncSessionLocal`): ldap_sync_service reads both at call time.

Skipped, connecting to nothing, unless HERD_TEST_PG_DSN names a database, and
skipped too when the named database does not answer; HERD_TEST_PG_REQUIRED=1
turns either skip into an error at setup, mirroring test_ldap_service_live.py's
HERD_TEST_LDAP_REQUIRED contract. See
test_advisory_lock_live_pg.py in services/common/tests for the full env
contract writeup (HERD_TEST_PG_DSN, HERD_TEST_PG_REQUIRED, issue #1401); this
file follows it identically through herd_common.pg_live_suite.

Two parts:

- the replica-busy tests take and release the lock on the named database itself
  and touch no table;
- the tests that run a sync each create a database of their own on the named
  server (so its user needs CREATEDB, as test_migration_model_parity_live_pg.py's
  does), build auth's tables there, and drop it. The reap is an UPDATE over the
  whole runs table and the counts below are over every session and advisory lock
  of the database, so neither may meet anyone else's. No directory is contacted:
  the database has no group mapping and the deactivation sweep is off, or, in the
  tests of a lost connection, a fake directory answers (_sync_directory.py).

A lock is lost by ending its backend, whose pid is read first, as the one holder
of an advisory lock in the test's own database, and then ended by that number. The
run's own backend, where a test ends it too, is the one pooled session there.

No sleep decides an outcome. The service engine's pool timeout is short, so a
run that needs a second pooled connection fails in seconds, not in 30.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import tempfile
import types
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from app import database
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.ldap_sync_run import LdapSyncRun
from app.models.user import Role, User
from app.services import ldap_service, ldap_sync_service
from app.tasks import ldap_sync_loop
from app.utils.jwt import create_access_token
from herd_common import advisory_lock
from herd_common.advisory_lock import session_unlock
from herd_common.database import engine_options
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import event, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.sql.dml import Update

from tests._sync_directory import SyncDirectory

_PG = pg_live_target()
PG_DSN = _PG.dsn


pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture(autouse=True)
def _own_in_process_lock(monkeypatch):
    """A lock of the test's own, so one that is left held fails its own test only."""
    monkeypatch.setattr(ldap_sync_service, "_sync_lock", asyncio.Lock())


@pytest.fixture
async def pg_engine(monkeypatch):
    """Point app.database's module-level engine at real Postgres for the
    duration of the test, then restore it. _SyncSlot resolves
    `database.engine` fresh on every call (see module docstring), so this
    monkeypatch is sufficient with no production code changes."""
    engine = create_async_engine(PG_DSN)
    monkeypatch.setattr(database, "engine", engine)
    yield engine
    await engine.dispose()


@pytest.fixture(autouse=True)
async def _clean_advisory_lock_key():
    """Belt-and-suspenders: release the fixed _ADVISORY_LOCK_KEY on the
    configured Postgres before and after each test, in case a prior crashed
    run (this file or a stray process) left it held. pg_advisory_unlock on a
    key this session never locked is a documented no-op (returns false),
    never an error, so this is safe to call unconditionally."""
    if _PG.failure is not None:
        yield
        return
    engine = create_async_engine(PG_DSN)
    try:
        async with engine.connect() as conn:
            await session_unlock(conn, ldap_sync_service._ADVISORY_LOCK_KEY)
            await conn.commit()
    except Exception:
        pass
    finally:
        await engine.dispose()
    yield
    try:
        engine = create_async_engine(PG_DSN)
        async with engine.connect() as conn:
            await session_unlock(conn, ldap_sync_service._ADVISORY_LOCK_KEY)
            await conn.commit()
        await engine.dispose()
    except Exception:
        pass


async def test_sync_slot_replica_busy_when_another_connection_holds_the_lock(pg_engine):
    """Simulates another auth replica already running a sync: a raw
    connection (not going through _SyncSlot) takes the SAME advisory lock
    key _SyncSlot uses, then _SyncSlot.__aenter__ on THIS process must
    raise SyncBusyError with reason == "replica" (pinning the exact string,
    per the issue: this is the branch no test has ever exercised)."""
    from herd_common.advisory_lock import session_try_lock

    other_replica_conn = await pg_engine.connect()
    acquired = await session_try_lock(other_replica_conn, ldap_sync_service._ADVISORY_LOCK_KEY)
    assert acquired is True
    await other_replica_conn.commit()

    try:
        with pytest.raises(ldap_sync_service.SyncBusyError) as exc_info:
            async with ldap_sync_service._SyncSlot():
                pytest.fail("should not have acquired the slot while another replica holds it")
        assert exc_info.value.reason == "replica"

        # The failed __aenter__ must not have left the in-process asyncio
        # lock held (it releases everything it acquired before raising),
        # so a second attempt (still contended by the other replica) fails
        # the SAME way rather than a different, in-process "in_process".
        with pytest.raises(ldap_sync_service.SyncBusyError) as exc_info_2:
            async with ldap_sync_service._SyncSlot():
                pytest.fail("should still be busy: the other replica has not released")
        assert exc_info_2.value.reason == "replica"
    finally:
        await session_unlock(other_replica_conn, ldap_sync_service._ADVISORY_LOCK_KEY)
        await other_replica_conn.close()


async def test_sync_slot_acquires_cleanly_once_the_other_replica_releases(pg_engine):
    """After the contending replica releases, _SyncSlot must acquire
    cleanly (no lingering SyncBusyError from a stale lock), and its own
    __aexit__ must release the advisory lock so a THIRD acquire attempt
    also succeeds (proving the lock doesn't leak past the context)."""
    from herd_common.advisory_lock import session_try_lock

    other_replica_conn = await pg_engine.connect()
    acquired = await session_try_lock(other_replica_conn, ldap_sync_service._ADVISORY_LOCK_KEY)
    assert acquired is True
    await other_replica_conn.commit()

    with pytest.raises(ldap_sync_service.SyncBusyError):
        async with ldap_sync_service._SyncSlot():
            pytest.fail("should still be busy before the release")

    await session_unlock(other_replica_conn, ldap_sync_service._ADVISORY_LOCK_KEY)
    await other_replica_conn.close()

    # Released: _SyncSlot now acquires cleanly.
    async with ldap_sync_service._SyncSlot() as slot:
        assert slot.lock_conn is not None

    # __aexit__ released the advisory lock (and closed lock_conn), so a
    # fresh contender can now take it too.
    contender = await pg_engine.connect()
    try:
        acquired = await session_try_lock(contender, ldap_sync_service._ADVISORY_LOCK_KEY)
        assert acquired is True
        await contender.commit()
    finally:
        await session_unlock(contender, ldap_sync_service._ADVISORY_LOCK_KEY)
        await contender.close()


# ---------------------------------------------------------------------------
# The lock's own connection (issue #2175), each test on a database of its own.
# ---------------------------------------------------------------------------

POOL_TIMEOUT_SECONDS = 2
COORDINATION_TIMEOUT = 15
# On every pooled session of a _Replica. The lock's engine copies only the URL, so a
# session without it is a lock connection.
POOLED = "ldap-sync-test-pool"
STALE_AGE = timedelta(days=30)


class _Replica:
    """A service engine with a pool of one connection (DB_POOL_SIZE=1,
    DB_MAX_OVERFLOW=0, make_database's other options), counting how many pooled
    connections are out at once."""

    def __init__(self, url) -> None:
        self.engine = create_async_engine(
            url,
            **engine_options(str(url), pool_size=1, max_overflow=0),
            pool_timeout=POOL_TIMEOUT_SECONDS,
            connect_args={"server_settings": {"search_path": "auth", "application_name": POOLED}},
        )
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.out = self.peak = 0
        event.listen(self.engine.sync_engine, "checkout", self._checkout)
        event.listen(self.engine.sync_engine, "checkin", self._checkin)

    def _checkout(self, *_args) -> None:
        self.out += 1
        self.peak = max(self.peak, self.out)

    def _checkin(self, *_args) -> None:
        self.out -= 1

    def become_this_process(self, monkeypatch) -> None:
        monkeypatch.setattr(database, "engine", self.engine)
        monkeypatch.setattr(database, "AsyncSessionLocal", self.sessions)


class _Observer:
    """Reads the server's view of the test's database from outside it."""

    def __init__(self, admin_engine, name: str) -> None:
        self._engine = admin_engine
        self._name = name

    async def _pids(self, sql: str) -> set[int]:
        async with self._engine.connect() as conn:
            return set((await conn.execute(text(sql), {"name": self._name})).scalars())

    async def session_pids(self, *, pooled: bool) -> set[int]:
        return await self._pids(
            "SELECT pid FROM pg_stat_activity WHERE datname = :name "
            f"AND application_name {'=' if pooled else '<>'} '{POOLED}'"
        )

    async def lock_pids(self) -> set[int]:
        return await self._pids(
            "SELECT l.pid FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
            "WHERE l.locktype = 'advisory' AND l.granted AND d.datname = :name"
        )

    async def state_of(self, pid: int) -> str:
        async with self._engine.connect() as conn:
            return await conn.scalar(
                text("SELECT state FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid}
            )

    async def terminate(self, *pids: int) -> None:
        async with self._engine.connect() as conn:
            for pid in pids:
                assert await conn.scalar(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
        await self.until_no_lock_connection(f"backends {pids} were terminated")

    async def end_session(self, pid: int) -> None:
        """End one backend and wait until the server has."""
        async with self._engine.connect() as conn:
            assert await conn.scalar(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
            async with asyncio.timeout(COORDINATION_TIMEOUT):
                while await conn.scalar(
                    text("SELECT count(*) FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid}
                ):
                    await asyncio.sleep(0.01)

    async def accept_connections(self, accept: bool) -> None:
        """Whether the test's database takes new connections, as after a restart that
        is not over yet. Open ones stay."""
        async with self._engine.connect() as conn:
            await conn.exec_driver_sql(f'ALTER DATABASE "{self._name}" ALLOW_CONNECTIONS {accept}')

    async def waiting_on_a_row(self, *, seconds: float = 0) -> bool:
        """Whether a pooled session waits for another one's row lock, in a statement that
        began at least `seconds` ago."""
        return bool(
            await self._pids(
                "SELECT pid FROM pg_stat_activity WHERE datname = :name "
                f"AND application_name = '{POOLED}' AND wait_event_type = 'Lock' "
                f"AND clock_timestamp() - query_start >= interval '{seconds} seconds'"
            )
        )

    async def until_no_lock_connection(self, context: str) -> None:
        """No session outside the pools and no advisory lock on any session. Postgres
        ends a session a moment after its client goes, so read until it has; fails
        when it never does."""
        deadline = asyncio.get_running_loop().time() + COORDINATION_TIMEOUT
        while True:
            sessions, locks = await self.session_pids(pooled=False), await self.lock_pids()
            if not sessions and not locks:
                return
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError(f"left over: sessions {sessions}, locks {locks} ({context})")
            await asyncio.sleep(0.01)

    async def assert_nothing_left(self, *replicas: _Replica, context: str = "") -> None:
        """No advisory lock, no session outside the pools, no pooled connection still
        out, no more pooled sessions than the pools hold, and the in-process lock
        free."""
        assert not ldap_sync_service._sync_lock.locked(), context
        assert [r.engine.pool.checkedout() for r in replicas] == [0] * len(replicas), context
        await self.until_no_lock_connection(context)
        # At most: a pooled connection invalidated by a cancellation leaves an empty
        # place in its pool.
        assert len(await self.session_pids(pooled=True)) <= len(replicas), context


@pytest.fixture
async def own_database(monkeypatch):
    """(observer, url) of a new database with auth's tables, dropped afterwards."""
    monkeypatch.setattr(settings, "auth_method", "ldap")
    monkeypatch.setattr(settings, "ldap_sync_deactivation_enabled", False)
    name = f"herd_ldap_sync_{uuid.uuid4().hex[:12]}"
    admin = create_async_engine(PG_DSN, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            await conn.exec_driver_sql(f'CREATE DATABASE "{name}"')
        url = make_url(PG_DSN).set(database=name)
        setup = _Replica(url)
        async with setup.engine.begin() as conn:
            await conn.exec_driver_sql("CREATE SCHEMA auth")
        await assert_connected_schema(setup.engine, "auth")
        async with setup.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await setup.engine.dispose()
        yield _Observer(admin, name), url
    finally:
        async with admin.connect() as conn:
            await conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.dispose()


@pytest.fixture
async def observer(own_database):
    return own_database[0]


@pytest.fixture
async def replica(own_database, monkeypatch):
    replica = _Replica(own_database[1])
    replica.become_this_process(monkeypatch)
    yield replica
    for task in list(ldap_sync_service._background_tasks):
        await asyncio.wait({task}, timeout=COORDINATION_TIMEOUT)
    await replica.engine.dispose()


async def _seed_corpse(replica: _Replica) -> uuid.UUID:
    async with replica.sessions() as session:
        corpse = LdapSyncRun(
            trigger="interval", status="running", started_at=datetime.now(timezone.utc) - STALE_AGE
        )
        session.add(corpse)
        await session.commit()
        return corpse.id


async def _runs(replica: _Replica) -> dict[uuid.UUID, tuple[str, str, str | None]]:
    async with replica.sessions() as session:
        rows = (await session.execute(select(LdapSyncRun))).scalars()
        return {run.id: (run.trigger, run.status, run.error) for run in rows}


def _around_execute_run(monkeypatch, before):
    """Await `before(db)` inside the slot, right before the real execute_run."""
    real = ldap_sync_service.execute_run

    async def wrapped(db, run):
        await before(db)
        return await real(db, run)

    monkeypatch.setattr(ldap_sync_service, "execute_run", wrapped)


async def _pid(db) -> int:
    return await db.scalar(text("SELECT pg_backend_pid()"))


async def _drain_background() -> None:
    for task in list(ldap_sync_service._background_tasks):
        await asyncio.wait_for(task, timeout=COORDINATION_TIMEOUT)


async def test_an_interval_run_completes_on_a_pool_of_one(replica, observer, monkeypatch):
    """Issue #2175. The run writes its row and the reap flips the corpse, with one
    pooled connection out at a time, while the lock sits on a backend that is not
    the pool's and is idle outside any transaction."""
    corpse = await _seed_corpse(replica)
    seen = {}

    async def look(db):
        seen["run_pid"] = await _pid(db)
        seen["lock_pids"] = await observer.lock_pids()
        (lock_pid,) = seen["lock_pids"]
        seen["lock_state"] = await observer.state_of(lock_pid)

    _around_execute_run(monkeypatch, look)
    replica.peak = 0
    await ldap_sync_loop._run_interval_tick()

    assert replica.peak == 1
    assert len(seen["lock_pids"]) == 1 and seen["run_pid"] not in seen["lock_pids"]
    assert seen["lock_state"] == "idle"
    runs = await _runs(replica)
    assert runs.pop(corpse) == ("interval", "failed", ldap_sync_service.STALE_RUN_ERROR)
    assert list(runs.values()) == [("interval", "success", None)]
    await observer.assert_nothing_left(replica)


async def test_sync_now_completes_on_a_pool_of_one(replica, observer, monkeypatch):
    """The same through the route, whose role check reads the user on the request's
    own session. The 202 leaves the lock held for the background task, which ends it."""
    corpse = await _seed_corpse(replica)
    admin_id = uuid.uuid4()
    async with replica.sessions() as session:
        session.add(
            User(
                id=admin_id, email="a@test.com", username="a", role=Role.SUPERADMIN, is_active=True
            )
        )
        await session.commit()

    async def request_session():
        async with replica.sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_session)
    go_on = asyncio.Event()

    async def hold(_db):
        await go_on.wait()

    _around_execute_run(monkeypatch, hold)
    token = create_access_token({"sub": str(admin_id), "role": "superadmin"})
    replica.peak = 0
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/admin/ldap-sync/run", headers={"Authorization": f"Bearer {token}"}
            )
        assert response.status_code == 202, response.text
        assert len(await observer.lock_pids()) == 1, "the lock outlives the request"
        assert ldap_sync_service._sync_lock.locked()
    finally:
        go_on.set()
    await _drain_background()

    assert replica.peak == 1
    runs = await _runs(replica)
    assert runs.pop(corpse) == ("interval", "failed", ldap_sync_service.STALE_RUN_ERROR)
    assert runs == {uuid.UUID(response.json()["run_id"]): ("manual", "success", None)}
    await observer.assert_nothing_left(replica)


async def _run_directly(replica) -> None:
    async with replica.sessions() as db:
        await ldap_sync_service.run_sync(db)


async def _run_in_the_background(replica) -> None:
    await ldap_sync_service.start_background_run("manual")
    await _drain_background()


PATHS = pytest.mark.parametrize("path", [_run_directly, _run_in_the_background])


@PATHS
async def test_a_run_that_raises_leaves_no_lock_and_no_session(
    path, replica, observer, monkeypatch
):
    held = []

    async def raising(_db, _run):
        held.append(await observer.lock_pids())
        raise RuntimeError("the run failed")

    monkeypatch.setattr(ldap_sync_service, "execute_run", raising)
    if path is _run_directly:
        with pytest.raises(RuntimeError, match="the run failed"):
            await path(replica)
    else:
        await path(replica)  # the task logs it: nobody awaits a background run
    assert [len(pids) for pids in held] == [1]
    await observer.assert_nothing_left(replica)


@PATHS
async def test_a_failed_unlock_ends_the_lock_with_its_session(
    path, replica, observer, monkeypatch, caplog
):
    """The connection is alive and still holds the lock when the unlock raises: only
    ending the session drops it. The run's own outcome stands."""
    held = []

    async def unlock_fails(_conn, _key):
        held.append(await observer.lock_pids())
        raise RuntimeError("unlock failed")

    monkeypatch.setattr(advisory_lock, "session_unlock", unlock_fails)
    await path(replica)
    assert [len(pids) for pids in held] == [1]
    assert "ldap_sync_advisory_unlock_failed" in [getattr(r, "action", "") for r in caplog.records]
    assert [status for _, status, _ in (await _runs(replica)).values()] == ["success"]
    await observer.assert_nothing_left(replica)


async def test_a_hand_off_that_fails_releases_the_slot(replica, observer, monkeypatch):
    """The task cannot be created after the lock was taken: start_background_run
    still owns the slot and releases it."""
    held = []

    def no_task(coro, **_kwargs):
        held.append(ldap_sync_service._sync_lock.locked())
        raise RuntimeError("no task")

    with monkeypatch.context() as patched:
        patched.setattr(asyncio, "Task", no_task)
        with pytest.raises(RuntimeError, match="no task"):
            await ldap_sync_service.start_background_run("manual")
    assert held == [True]
    await observer.assert_nothing_left(replica)


async def test_a_task_cancelled_before_the_loop_runs_it_again_releases_the_slot(replica, observer):
    """A task cancelled before its first step never runs its body, so a finally
    in it never runs either; the hand-off runs that first step itself."""
    await ldap_sync_service.start_background_run("manual")
    (task,) = ldap_sync_service._background_tasks
    task.cancel()
    await asyncio.wait({task}, timeout=COORDINATION_TIMEOUT)
    assert task.cancelled()
    await observer.assert_nothing_left(replica)


class _Phase:
    """Where in the slot's life the code is: "opening" (the lock's connection and the
    try-lock), "held", "asking" (whether it is still held), "unlocking", or "closing"
    (the connection, after the unlock)."""

    def __init__(self, monkeypatch) -> None:
        self.now = "opening"
        try_lock, unlock = advisory_lock.session_try_lock, advisory_lock.session_unlock
        held = advisory_lock.session_lock_held

        async def session_try_lock(conn, key):
            self.now = "opening"
            acquired = await try_lock(conn, key)
            self.now = "held"
            return acquired

        async def session_lock_held(conn, key):
            self.now = "asking"
            answer = await held(conn, key)
            self.now = "held"
            return answer

        async def session_unlock(conn, key):
            self.now = "unlocking"
            await unlock(conn, key)
            self.now = "closing"

        monkeypatch.setattr(advisory_lock, "session_try_lock", session_try_lock)
        monkeypatch.setattr(advisory_lock, "session_unlock", session_unlock)
        monkeypatch.setattr(advisory_lock, "session_lock_held", session_lock_held)


async def _cancelled_at(coro, position: int, suspensions: list[str], phase: _Phase):
    return await _drive(coro, position, suspensions, phase)


@types.coroutine
def _drive(coro, position: int, suspensions: list[str], phase: _Phase):
    """Await coro, cancelling the task that runs it at its position-th suspension,
    the way Task.cancel() does it: the future waited on is cancelled, and
    CancelledError is raised at that await. `suspensions` gains the phase of each."""
    resume, value = coro.send, None
    while True:
        try:
            waited_on = resume(value)
        except StopIteration as done:
            return done.value
        suspensions.append(phase.now)
        if len(suspensions) == position:
            asyncio.current_task().cancel()
        try:
            value = yield waited_on
            resume = coro.send
        except BaseException as raised:
            resume, value = coro.throw, raised


async def _cancel_at_every_await(run_once, observer, replica, phase) -> set[str]:
    """run_once(position, suspensions) for position 1, 2, ... until one run ends
    before its position is reached. After each: nothing left. Returns the phases a
    cancellation landed in. Each run starts with an empty pool: a cancellation can
    cost the pool its connection, and a run that has to connect again has more
    awaits, so the positions of two runs would not be the same awaits."""
    phases: set[str] = set()
    position = 0
    while True:
        position += 1
        suspensions: list[str] = []
        phase.now = "opening"
        await replica.engine.dispose()
        cancelled = await run_once(position, suspensions)
        await observer.assert_nothing_left(replica, context=f"cancelled at await {position}")
        if len(suspensions) < position:
            assert not cancelled
            return phases
        assert cancelled, f"the cancellation at await {position} was swallowed"
        phases.add(suspensions[position - 1])


async def _ends_cancelled(coro) -> bool:
    task = asyncio.create_task(coro)
    await asyncio.wait({task}, timeout=COORDINATION_TIMEOUT)
    if task.cancelled():
        return True
    task.result()
    return False


async def test_a_run_cancelled_at_any_await_leaves_no_lock_and_no_session(
    replica, observer, monkeypatch
):
    phase = _Phase(monkeypatch)

    async def run_once(position, suspensions):
        async with replica.sessions() as db:
            run = ldap_sync_service.run_sync(db)
            return await _ends_cancelled(_cancelled_at(run, position, suspensions, phase))

    phases = await _cancel_at_every_await(run_once, observer, replica, phase)
    assert phases == {"opening", "held", "unlocking", "closing"}


async def test_sync_now_cancelled_at_any_await_before_the_hand_off_leaves_nothing(
    replica, observer, monkeypatch
):
    """The request's half, up to the hand-off. The task's own awaits are the next test's."""
    phase = _Phase(monkeypatch)

    async def run_once(position, suspensions):
        start = ldap_sync_service.start_background_run("manual")
        cancelled = await _ends_cancelled(_cancelled_at(start, position, suspensions, phase))
        await _drain_background()
        return cancelled

    phases = await _cancel_at_every_await(run_once, observer, replica, phase)
    assert phases == {"opening", "held"}


async def test_a_background_run_cancelled_at_any_await_leaves_nothing(
    replica, observer, monkeypatch
):
    """The task's half, from its first await to the end of the release."""
    phase = _Phase(monkeypatch)
    real = ldap_sync_service._run_in_background

    async def run_once(position, suspensions):
        monkeypatch.setattr(
            ldap_sync_service,
            "_run_in_background",
            lambda run_id, slot: _cancelled_at(real(run_id, slot), position, suspensions, phase),
        )
        await ldap_sync_service.start_background_run("manual")
        (task,) = ldap_sync_service._background_tasks
        await asyncio.wait({task}, timeout=COORDINATION_TIMEOUT)
        return task.cancelled()

    phases = await _cancel_at_every_await(run_once, observer, replica, phase)
    assert phases == {"held", "unlocking", "closing"}


async def test_another_replica_stays_out_while_a_run_holds_the_lock(
    own_database, replica, observer
):
    """Two service engines on one database, each with its own in-process lock. The
    refused replica reaps nothing, writes no row, and leaves no session."""
    corpse = await _seed_corpse(replica)
    other = _Replica(own_database[1])

    async def other_replica_runs() -> None:
        with pytest.MonkeyPatch.context() as patched:
            other.become_this_process(patched)
            patched.setattr(ldap_sync_service, "_sync_lock", asyncio.Lock())
            try:
                async with other.sessions() as db:
                    await ldap_sync_service.run_sync(db)
            finally:
                assert not ldap_sync_service._sync_lock.locked()

    try:
        async with ldap_sync_service._SyncSlot():
            held_by = await observer.lock_pids()
            with pytest.raises(ldap_sync_service.SyncBusyError) as refused:
                await other_replica_runs()
            assert refused.value.reason == "replica"
            assert await observer.lock_pids() == held_by and len(held_by) == 1
            assert await _runs(replica) == {corpse: ("interval", "running", None)}
        await observer.assert_nothing_left(replica, other)

        await other_replica_runs()
        runs = await _runs(replica)
        assert runs.pop(corpse)[1:] == ("failed", ldap_sync_service.STALE_RUN_ERROR)
        assert [status for _, status, _ in runs.values()] == ["success"]
        await observer.assert_nothing_left(replica, other)
    finally:
        await other.engine.dispose()


# ---------------------------------------------------------------------------
# A run whose lock is lost stops before its next write (issue #2193, IAM-SERIAL-5).
# ---------------------------------------------------------------------------


@pytest.fixture
def directory(replica, monkeypatch):
    return SyncDirectory(monkeypatch, replica.sessions)


async def _lose_the_lock(observer) -> None:
    (lock_pid,) = await observer.lock_pids()
    await observer.terminate(lock_pid)
    assert await observer.lock_pids() == set(), "another replica can start here"


async def _lose_every_connection(observer) -> None:
    """What a Postgres restart ends: the lock's backend and the run's own pooled one,
    which has a transaction open here, so the run's next statement on it raises."""
    (lock_pid,) = await observer.lock_pids()
    (run_pid,) = await observer.session_pids(pooled=True)
    assert await observer.state_of(run_pid) == "idle in transaction"
    await observer.terminate(run_pid, lock_pid)
    async with asyncio.timeout(COORDINATION_TIMEOUT):
        while await observer.session_pids(pooled=True):
            await asyncio.sleep(0.01)


def _after_the_first_mapping(monkeypatch, then) -> None:
    """Await `then()` once, between the first mapping's last write and what follows."""
    real = ldap_sync_service._reconcile_mapping
    finished = []

    async def wrapped(*args, **kwargs):
        credited = await real(*args, **kwargs)
        finished.append(kwargs["group_dn"])
        if len(finished) == 1:
            await then()
        return credited

    monkeypatch.setattr(ldap_sync_service, "_reconcile_mapping", wrapped)


def _logged(caplog, action: str) -> list:
    return [r for r in caplog.records if getattr(r, "action", "") == action]


@PATHS
@pytest.mark.parametrize("lose", [_lose_the_lock, _lose_every_connection])
async def test_a_run_whose_lock_backend_ends_between_two_mappings_stops_there(
    lose, path, replica, observer, directory, monkeypatch, caplog
):
    """The second mapping and the sweep write nothing, the row says why, nothing is
    left of the lock, and the next run starts and does the rest. The same when the
    run's own connection is gone too and its rollback raises."""
    corpse = await _seed_corpse(replica)
    await directory.seed(2)
    _after_the_first_mapping(monkeypatch, lambda: lose(observer))

    await path(replica)
    assert directory.calls == ["group0"]
    await directory.assert_rows(synced=1, swept=False)
    runs = await _runs(replica)
    assert runs.pop(corpse) == ("interval", "failed", ldap_sync_service.STALE_RUN_ERROR)
    ((stopped, row),) = runs.items()
    assert row == ("manual", "failed", ldap_sync_service.LOCK_LOST_ERROR)
    async with replica.sessions() as session:
        run = await session.get(LdapSyncRun, stopped)
    assert (run.members_added, run.users_deactivated, run.users_reactivated) == (1, 0, 0)
    assert run.finished_at is not None
    (record,) = _logged(caplog, "ldap_sync_run_lock_lost")
    assert (record.run_id, record.step) == (str(stopped), "mapping")
    assert record.error_class, "the read raised: its backend was gone"
    await observer.assert_nothing_left(replica)

    await path(replica)
    await directory.assert_rows(synced=2, swept=True)
    runs = await _runs(replica)
    assert runs.pop(stopped) == row and runs.pop(corpse)
    assert list(runs.values()) == [("manual", "success", None)]
    await observer.assert_nothing_left(replica)


async def test_an_admin_reads_why_a_run_that_lost_its_lock_stopped(
    replica, observer, directory, monkeypatch
):
    """Sync-now and the run read, through the routes the LDAP Sync page calls."""
    admin_id = uuid.uuid4()
    async with replica.sessions() as session:
        session.add(
            User(
                id=admin_id, email="a@test.com", username="a", role=Role.SUPERADMIN, is_active=True
            )
        )
        await session.commit()

    async def request_session():
        async with replica.sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_session)
    await directory.seed(2)
    _after_the_first_mapping(monkeypatch, lambda: _lose_the_lock(observer))
    token = create_access_token({"sub": str(admin_id), "role": "superadmin"})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        started = await client.post("/admin/ldap-sync/run")
        assert started.status_code == 202, started.text
        await _drain_background()
        run = (await client.get(f"/admin/ldap-sync/runs/{started.json()['run_id']}")).json()
    assert (run["status"], run["error"], run["members_added"], run["detail"]) == (
        "failed",
        "stopped early: the run lost its database lock; changes already made are kept, "
        "and the next run does the rest",
        1,
        {},
    )
    await observer.assert_nothing_left(replica)


async def test_a_run_that_lost_its_lock_writes_nothing_beside_another_replicas_run(
    own_database, replica, observer, directory, monkeypatch
):
    """What the lost lock lets happen: another replica runs to its end between two
    mappings of the first run, which then stops."""
    other = _Replica(own_database[1])
    await directory.seed(2)

    async def another_replica_runs() -> None:
        await _lose_the_lock(observer)
        with pytest.MonkeyPatch.context() as patched:
            other.become_this_process(patched)
            patched.setattr(ldap_sync_service, "_sync_lock", asyncio.Lock())
            patched.setattr(ldap_sync_service, "_current_slot", None)
            await _run_directly(other)
        directory.calls.append("the other run ended")

    _after_the_first_mapping(monkeypatch, another_replica_runs)
    try:
        await _run_directly(replica)
        other_runs = ["group0", "group1", "listing"]
        assert directory.calls == ["group0", *other_runs, "the other run ended"]
        await directory.assert_rows(synced=2, swept=True)
        runs = (await _runs(replica)).values()
        assert sorted((status, error) for _, status, error in runs) == [
            ("failed", ldap_sync_service.LOCK_LOST_ERROR),
            ("success", None),
        ]
        await observer.assert_nothing_left(replica, other)
    finally:
        await other.engine.dispose()


async def test_a_lock_lost_while_the_directory_is_listed_stops_the_sweeps_writes(
    replica, observer, directory, caplog
):
    async def lose_it_in_the_listing(name):
        if name == "listing":
            await _lose_the_lock(observer)

    directory.during = lose_it_in_the_listing
    await directory.seed(1)
    await _run_directly(replica)
    assert directory.calls == ["group0", "listing"]
    await directory.assert_rows(synced=1, swept=False)
    ((_, status, error),) = (await _runs(replica)).values()
    assert (status, error) == ("failed", ldap_sync_service.LOCK_LOST_ERROR)
    assert [r.step for r in _logged(caplog, "ldap_sync_run_lock_lost")] == ["sweep_writes"]
    await observer.assert_nothing_left(replica)


async def test_a_lock_lost_in_the_last_mapping_lets_the_run_finish_and_the_slot_go(
    replica, observer, directory, monkeypatch, caplog
):
    """The limit IAM-SERIAL-5 states: a lock lost inside a mapping is noticed before
    the next step, and with the sweep off there is none. The run ends as it would
    have, and the release logs the failed unlock and frees the in-process lock."""
    monkeypatch.setattr(settings, "ldap_sync_deactivation_enabled", False)

    async def lose_it_in_the_mapping(_name):
        await _lose_the_lock(observer)

    directory.during = lose_it_in_the_mapping
    await directory.seed(1)
    await _run_directly(replica)
    await directory.assert_rows(synced=1, swept=False)
    assert [status for _, status, _ in (await _runs(replica)).values()] == ["success"]
    assert _logged(caplog, "ldap_sync_advisory_unlock_failed")
    await observer.assert_nothing_left(replica)


def _slow_held_read(monkeypatch, seconds: float) -> None:
    """The real read, after `seconds` on the server, on the lock's own connection."""
    real = advisory_lock.session_lock_held

    async def slow(conn, key):
        await conn.execute(text("SELECT pg_sleep(:seconds)"), {"seconds": seconds})
        return await real(conn, key)

    monkeypatch.setattr(advisory_lock, "session_lock_held", slow)


async def test_a_held_lock_read_slowly_stops_nothing_and_opens_no_transaction(
    replica, observer, directory, monkeypatch
):
    _slow_held_read(monkeypatch, 0.1)
    states = []

    async def look(_name):
        (lock_pid,) = await observer.lock_pids()
        states.append(await observer.state_of(lock_pid))

    directory.during = look
    await directory.seed(2)
    await _run_directly(replica)
    assert states == ["idle"] * 3
    await directory.assert_rows(synced=2, swept=True)
    assert list((await _runs(replica)).values()) == [("manual", "success", None)]
    await observer.assert_nothing_left(replica)


async def test_a_held_read_the_server_does_not_answer_in_time_stops_the_run(
    replica, observer, directory, monkeypatch, caplog
):
    """The lock is still held here: a read cut off at the bound proves nothing, so the
    run stops, and its release ends the session and the lock."""
    monkeypatch.setattr(ldap_sync_service, "LOCK_HELD_READ_DEADLINE_SECONDS", 0.2)
    _slow_held_read(monkeypatch, 600)
    await directory.seed(1)
    async with asyncio.timeout(60):
        await _run_directly(replica)
    assert directory.calls == []
    await directory.assert_rows(synced=0, swept=False)
    ((_, status, error),) = (await _runs(replica)).values()
    assert (status, error) == ("failed", ldap_sync_service.LOCK_LOST_ERROR)
    (record,) = _logged(caplog, "ldap_sync_run_lock_lost")
    assert (record.step, record.error_class) == ("mapping", "TimeoutError")
    await observer.assert_nothing_left(replica)


async def test_a_run_with_a_mapping_cancelled_at_any_await_leaves_nothing(
    replica, observer, directory, monkeypatch
):
    """The reads of the lock's connection between the steps included. One full run
    first, so that every run after it has nothing to write and the same awaits."""
    await directory.seed(1)
    await _run_directly(replica)
    phase = _Phase(monkeypatch)

    async def run_once(position, suspensions):
        async with replica.sessions() as db:
            run = ldap_sync_service.run_sync(db)
            return await _ends_cancelled(_cancelled_at(run, position, suspensions, phase))

    phases = await _cancel_at_every_await(run_once, observer, replica, phase)
    assert phases == {"opening", "held", "asking", "unlocking", "closing"}
    await directory.assert_rows(synced=1, swept=True)


# ---------------------------------------------------------------------------
# A run keeps its own outcome when its connection is gone at its end (issue #2255,
# IAM-RUN-7).
# ---------------------------------------------------------------------------

COUNTS = (
    "users_provisioned",
    "members_added",
    "members_removed",
    "members_skipped",
    "users_deactivated",
    "users_reactivated",
)
SKIPPED_GROUP1 = {
    "skipped_groups": [
        {
            "group_dn": "cn=group1,dc=company,dc=local",
            "reason": "directory_unavailable",
            "error": "down",
        }
    ]
}


class _End:
    """The run is over and only its row is left to write: `reached()` says so, and from
    then on each hook of `at` is awaited once, at its point: "end" (before anything
    else), "write" (before the first statement of a try), "bounded" (before the write,
    after the statement that bounds the transaction's idle time), "written" (after the
    write, before anything else), "commit" (before the commit), "committed" (after the
    commit, before its answer). `writes` counts the tries."""

    def __init__(self, monkeypatch, observer) -> None:
        self.at: dict[str, object] = {}
        self.writes = 0
        self._reached = False
        self._observer = observer
        real_execute, real_commit = AsyncSession.execute, AsyncSession.commit
        real_write = ldap_sync_service._write_outcome

        async def write(*args):
            if self._reached:
                self.writes += 1
                await self._hook("write")
            return await real_write(*args)

        async def execute(session, statement, *args, **kwargs):
            if not (self._reached and isinstance(statement, Update)):
                return await real_execute(session, statement, *args, **kwargs)
            assert statement.table.name == "ldap_sync_runs"
            await self._hook("bounded")
            result = await real_execute(session, statement, *args, **kwargs)
            await self._hook("written")
            return result

        async def commit(session):
            if self._reached:
                await self._hook("commit")
            await real_commit(session)
            if self._reached:
                await self._hook("committed")

        monkeypatch.setattr(ldap_sync_service, "_write_outcome", write)
        monkeypatch.setattr(AsyncSession, "execute", execute)
        monkeypatch.setattr(AsyncSession, "commit", commit)

    async def reached(self) -> None:
        self._reached = True
        await self._hook("end")

    async def _hook(self, point: str) -> None:
        hook = self.at.pop(point, None)
        if hook is not None:
            await hook()

    def over(self) -> None:
        """The next run is not watched."""
        self._reached = False
        self.at.clear()

    async def end_the_backend(self, *, state: str) -> None:
        (pid,) = await self._observer.session_pids(pooled=True)
        assert await self._observer.state_of(pid) == state
        await self._observer.end_session(pid)


@pytest.fixture
def end(monkeypatch, observer, directory):
    return _End(monkeypatch, observer)


def _clean_end(monkeypatch, end: _End, *, read: bool = True) -> None:
    """The run's end is right after its sweep, whose last commit leaves no transaction;
    a read after it opens one, as the sweep's own reads do when it flips no one."""
    real = ldap_sync_service._run_deactivation_sweep

    async def wrapped(db, *args, **kwargs):
        await real(db, *args, **kwargs)
        if read:
            await db.execute(text("SELECT 1"))
        await end.reached()

    monkeypatch.setattr(ldap_sync_service, "_run_deactivation_sweep", wrapped)


def _stops_with(end: _End, directory, error: BaseException) -> None:
    async def during(name):
        if name == "group1":
            await end.reached()
            raise error

    directory.during = during


def _success(monkeypatch, end, directory, observer, read):
    _clean_end(monkeypatch, end, read=read)


def _partial(monkeypatch, end, directory, observer, read):
    async def during(name):
        if name == "group1":
            raise ldap_service.LdapUnavailableError("down")

    directory.during = during
    directory.listed.add("member1@company.local")  # else the sweep deactivates it too
    _clean_end(monkeypatch, end, read=read)


def _aborted(monkeypatch, end, directory, observer, read):
    monkeypatch.setattr(settings, "ldap_sync_deactivation_max_percent", 0)
    monkeypatch.setattr(settings, "ldap_sync_deactivation_min_count", 0)
    _clean_end(monkeypatch, end, read=read)


def _exception(monkeypatch, end, directory, observer, read):
    _stops_with(end, directory, RuntimeError("client bug"))


def _cancelled(monkeypatch, end, directory, observer, read):
    _stops_with(end, directory, asyncio.CancelledError())


def _lost_lock(monkeypatch, end, directory, observer, read):
    async def then():
        (lock_pid,) = await observer.lock_pids()
        await observer.end_session(lock_pid)
        await end.reached()

    _after_the_first_mapping(monkeypatch, then)


# way out: (status, error or what it starts with, counts in the order of COUNTS)
WAYS_OUT = {
    _success: ("success", None, (0, 2, 0, 0, 1, 1)),
    _partial: ("partial", None, (0, 1, 0, 0, 1, 1)),
    _aborted: ("aborted", "LDAP deactivation sweep aborted", (0, 2, 0, 0, 0, 1)),
    _exception: ("failed", "client bug", (0, 1, 0, 0, 0, 0)),
    _cancelled: ("failed", "cancelled during service shutdown", (0, 1, 0, 0, 0, 0)),
    _lost_lock: ("failed", ldap_sync_service.LOCK_LOST_ERROR, (0, 1, 0, 0, 0, 0)),
}
EVERY_WAY_OUT = pytest.mark.parametrize("way_out", WAYS_OUT, ids=lambda f: f.__name__.strip("_"))


async def _seed_foreign_runs(replica) -> dict[uuid.UUID, tuple]:
    """Another replica's run that is still running, and one that has ended: whole rows,
    which no run here may change. With any run already in the table."""
    now = datetime.now(timezone.utc)
    async with replica.sessions() as session:
        session.add(LdapSyncRun(trigger="interval", status="running", members_added=7))
        session.add(
            LdapSyncRun(
                trigger="manual",
                status="partial",
                started_at=now - timedelta(hours=1),
                finished_at=now - timedelta(minutes=59),
                users_deactivated=3,
                detail={"op_failures": [{"op": "add"}]},
            )
        )
        await session.commit()
    return await _whole_rows(replica)


async def _whole_rows(replica) -> dict[uuid.UUID, tuple]:
    async with replica.sessions() as session:
        rows = await session.execute(select(LdapSyncRun.__table__))
        return {row.id: tuple(row) for row in rows}


async def _own_row(replica, foreign) -> LdapSyncRun:
    """The one row beside the foreign ones, which are as seeded."""
    rows = await _whole_rows(replica)
    assert {run_id: rows.pop(run_id) for run_id in foreign} == foreign
    (run_id,) = rows
    async with replica.sessions() as session:
        return await session.get(LdapSyncRun, run_id)


def _assert_outcome(run: LdapSyncRun, way_out) -> None:
    status, error, counts = WAYS_OUT[way_out]
    assert run.status == status
    assert run.error is None if error is None else run.error.startswith(error)
    assert tuple(getattr(run, name) for name in COUNTS) == counts
    assert run.finished_at is not None
    if way_out is _partial:
        assert run.detail["skipped_groups"] == SKIPPED_GROUP1["skipped_groups"]
    if way_out is _aborted:
        assert [note["reason"] for note in run.detail["sweep"]] == ["breaker_tripped"]
    if way_out is _success:
        assert set(run.detail) == {"deactivated", "reactivated"}


def _assert_outcome_logged(record, run_id, way_out) -> None:
    status, _, counts = WAYS_OUT[way_out]
    assert (record.run_id, record.status) == (str(run_id), status)
    assert tuple(getattr(record, name) for name in COUNTS) == counts


async def _run_to_its_end(replica, way_out) -> None:
    cancelled = way_out is _cancelled
    with pytest.raises(asyncio.CancelledError) if cancelled else contextlib.nullcontext():
        async with asyncio.timeout(60):
            await _run_directly(replica)


POINTS = {
    # point: (hook, what pg_stat_activity says of the run's backend there)
    "transaction-open": ("end", "idle in transaction"),
    "no-transaction": ("write", "idle"),
    "before-the-write": ("bounded", "idle in transaction"),
    "between-write-and-commit": ("commit", "idle in transaction"),
    "commit-answer-lost": ("committed", "idle"),
}


@EVERY_WAY_OUT
@pytest.mark.parametrize("point", POINTS)
async def test_a_run_whose_backend_ends_at_its_end_keeps_its_outcome(
    way_out, point, replica, observer, directory, end, monkeypatch, caplog
):
    """Each way out of a run, with the run's own backend ended by its pid at each point
    of the last write. The row holds the outcome, the log holds it once, no other row
    changed, and the next run starts and ends."""
    caplog.set_level(logging.INFO, logger=ldap_sync_service.__name__)
    await directory.seed(2)
    foreign = await _seed_foreign_runs(replica)
    hook, state = POINTS[point]

    async def lose_it():
        await end.end_the_backend(state=state)
        if hook == "committed":
            raise ConnectionResetError("no answer to the commit")

    with monkeypatch.context() as patched:
        way_out(patched, end, directory, observer, point == "transaction-open")
        end.at[hook] = lose_it
        await _run_to_its_end(replica, way_out)
    assert end.at == {}, "the backend was ended"

    run = await _own_row(replica, foreign)
    _assert_outcome(run, way_out)
    (finished,) = _logged(caplog, "ldap_sync_run_finished")
    _assert_outcome_logged(finished, run.id, way_out)
    assert _logged(caplog, "ldap_sync_run_finalize_commit_failed") == []
    assert _logged(caplog, "ldap_sync_run_already_ended") == []
    await observer.assert_nothing_left(replica)

    end.over()
    directory.during = None
    await _run_directly(replica)
    await directory.assert_rows(synced=2, swept=True)
    rows = await _runs(replica)
    assert rows.pop(run.id)[1] == run.status
    assert sorted(status for _, status, _ in rows.values()) == ["partial", "running", "success"]


async def _lose_postgres(observer) -> None:
    """The lock's and the run's backends end, and no new connection is taken."""
    await observer.accept_connections(False)
    for pid in await observer.lock_pids() | await observer.session_pids(pooled=True):
        await observer.end_session(pid)


@EVERY_WAY_OUT
async def test_a_run_waits_a_short_time_for_a_postgres_that_comes_back(
    way_out, replica, observer, directory, end, monkeypatch, caplog
):
    """Connections are refused at the run's end and taken again after its second try:
    the third writes the row."""
    monkeypatch.setattr(ldap_sync_service, "OUTCOME_PAUSE_SECONDS", 0.01)
    await directory.seed(2)
    foreign = await _seed_foreign_runs(replica)

    async def a_try():
        if end.writes == 3:
            await observer.accept_connections(True)
        else:
            end.at["write"] = a_try

    way_out(monkeypatch, end, directory, observer, True)
    end.at |= {"end": lambda: _lose_postgres(observer), "write": a_try}
    await _run_to_its_end(replica, way_out)
    assert end.writes == 3
    run = await _own_row(replica, foreign)
    _assert_outcome(run, way_out)
    retries = _logged(caplog, "ldap_sync_run_outcome_retry")
    assert [record.tries for record in retries] == [1, 2]
    await observer.assert_nothing_left(replica)


@EVERY_WAY_OUT
async def test_a_run_no_connection_can_be_had_for_leaves_its_outcome_in_the_log(
    way_out, replica, observer, directory, end, monkeypatch, caplog
):
    """The one case the reaper is left with. The slot is free all the same, the next run
    starts, and the row is ended by the reaper once it is old enough."""
    monkeypatch.setattr(ldap_sync_service, "OUTCOME_PAUSE_SECONDS", 0.01)
    caplog.set_level(logging.INFO, logger=ldap_sync_service.__name__)
    await directory.seed(2)
    foreign = await _seed_foreign_runs(replica)

    async def a_try():
        if end.writes == 3:  # the last one: the pause after it would end past the window
            monkeypatch.setattr(ldap_sync_service, "OUTCOME_PAUSE_SECONDS", 3600)
        else:
            end.at["write"] = a_try

    with monkeypatch.context() as patched:
        way_out(patched, end, directory, observer, True)
        end.at |= {"end": lambda: _lose_postgres(observer), "write": a_try}
        with pytest.raises(asyncio.CancelledError if way_out is _cancelled else DBAPIError):
            await _run_directly(replica)
    assert end.writes == 3
    await observer.accept_connections(True)

    run = await _own_row(replica, foreign)
    assert (run.status, run.finished_at, run.members_added) == ("running", None, 0)
    (finished,) = _logged(caplog, "ldap_sync_run_finished")
    _assert_outcome_logged(finished, run.id, way_out)
    (failed,) = _logged(caplog, "ldap_sync_run_finalize_commit_failed")
    _assert_outcome_logged(failed, run.id, way_out)
    assert failed.exc_info is not None
    await observer.assert_nothing_left(replica)

    end.over()
    directory.during = None
    async with replica.sessions() as session:
        await session.execute(
            update(LdapSyncRun)
            .where(LdapSyncRun.id == run.id)
            .values(started_at=datetime.now(timezone.utc) - STALE_AGE)
        )
        await session.commit()
    await _run_directly(replica)
    rows = await _runs(replica)
    assert rows[run.id][1:] == ("failed", ldap_sync_service.STALE_RUN_ERROR)
    assert sorted(status for _, status, _ in rows.values()) == [
        "failed",
        "partial",
        "running",
        "success",
    ]


class _Wire:
    """A relay in front of Postgres, on a Unix socket of its own. `drop_the_pool()` is a
    network drop that neither side has noticed: what the pooled connections open by then
    send is lost, nothing comes back, and the server keeps their sessions. New connections
    work."""

    def __init__(self, url) -> None:
        self._url = url
        self._links: list[types.SimpleNamespace] = []
        self._tasks: set[asyncio.Task] = set()

    async def __aenter__(self) -> "_Wire":
        self._directory = tempfile.TemporaryDirectory(prefix="herd-wire-")
        folder = self._directory.name
        self._server = await asyncio.start_unix_server(self._accept, f"{folder}/.s.PGSQL.5432")
        self.url = self._url.set(host=None, port=5432, query={"host": folder})
        return self

    async def __aexit__(self, *_exc) -> None:
        self._server.close()
        for link in self._links:
            link.client.close()
            link.server.close()
        async with asyncio.timeout(COORDINATION_TIMEOUT):
            await asyncio.gather(*self._tasks)
        self._directory.cleanup()

    def drop_the_pool(self) -> int:
        dropped = [link for link in self._links if link.pooled and not link.dropped]
        for link in dropped:
            link.dropped = True
        return len(dropped)

    async def _accept(self, reader, writer) -> None:
        self._tasks.add(asyncio.current_task())
        server_reader, server_writer = await asyncio.open_connection(self._url.host, self._url.port)
        link = types.SimpleNamespace(
            client=writer, server=server_writer, pooled=False, dropped=False
        )
        self._links.append(link)
        await asyncio.gather(
            self._pump(link, reader, server_writer), self._pump(link, server_reader, writer)
        )

    async def _pump(self, link, source, sink) -> None:
        with contextlib.suppress(ConnectionError):
            while data := await source.read(65536):
                link.pooled = link.pooled or POOLED.encode() in data
                if not link.dropped:
                    sink.write(data)
                    await sink.drain()
        if not link.dropped:
            sink.close()


@pytest.mark.parametrize("way_out", [_success, _exception, _cancelled], ids=lambda f: f.__name__)
async def test_a_run_whose_connection_stops_answering_at_its_end_keeps_its_outcome(
    way_out, own_database, replica, observer, directory, end, monkeypatch, caplog
):
    """With the real bounds: the statement that is never answered is given up after 5
    seconds, and the row is written on a new connection. Closing the old one can take 2
    seconds more, so at most 17 pass (the rollback, 5 + 2, then the window)."""
    assert (
        ldap_sync_service.OUTCOME_TRY_SECONDS,
        ldap_sync_service.OUTCOME_WINDOW_SECONDS,
        ldap_sync_service.OUTCOME_PAUSE_SECONDS,
    ) == (5, 10, 1)
    clock = asyncio.get_running_loop().time
    await directory.seed(2)
    foreign = await _seed_foreign_runs(replica)
    async with _Wire(own_database[1]) as wire:
        behind = _Replica(wire.url)
        behind.become_this_process(monkeypatch)
        way_out(monkeypatch, end, directory, observer, True)
        ended = []

        async def drop():
            assert wire.drop_the_pool() == 1
            ended.append(clock())

        end.at["end"] = drop
        try:
            await _run_to_its_end(behind, way_out)
            took = clock() - ended[0]
        finally:
            await behind.engine.dispose()
    assert 5 <= took < 17
    _assert_outcome(await _own_row(replica, foreign), way_out)


async def test_a_drop_the_server_has_not_noticed_does_not_hold_the_row_against_the_run(
    own_database, replica, observer, directory, end, monkeypatch, caplog
):
    """With the real bounds: the network drops right after the write was answered, so the
    server keeps the old session and its lock on the row, and hears no commit. It ends
    that session itself after OUTCOME_IDLE_SECONDS, which lets the second try write the
    row inside the window. Nothing else here ends the session: the relay stays open."""
    await directory.seed(2)
    foreign = await _seed_foreign_runs(replica)
    others = await observer.session_pids(pooled=True)
    holder = []
    async with _Wire(own_database[1]) as wire:
        behind = _Replica(wire.url)
        behind.become_this_process(monkeypatch)
        _success(monkeypatch, end, directory, observer, True)

        async def drop():
            (pid,) = await observer.session_pids(pooled=True) - others
            assert await observer.state_of(pid) == "idle in transaction"
            holder.append(pid)
            assert wire.drop_the_pool() == 1

        end.at["written"] = drop
        try:
            await _run_to_its_end(behind, _success)
            assert holder[0] not in await observer.session_pids(pooled=True)
            run = await _own_row(replica, foreign)
        finally:
            await behind.engine.dispose()
    _assert_outcome(run, _success)
    assert end.writes == 2
    (retry,) = _logged(caplog, "ldap_sync_run_outcome_retry")
    assert retry.error_class == "TimeoutError"
    assert _logged(caplog, "ldap_sync_run_already_ended") == []
    assert not ldap_sync_service._sync_lock.locked()


async def test_a_run_that_stalls_longer_than_the_idle_bound_still_writes_its_outcome(
    replica, observer, directory, end, monkeypatch, caplog
):
    """The process stops between the write and its commit until Postgres has ended the
    live transaction: a failed try like any other, and the next one writes the row."""
    monkeypatch.setattr(ldap_sync_service, "OUTCOME_IDLE_SECONDS", 0.05)
    monkeypatch.setattr(ldap_sync_service, "OUTCOME_TRY_SECONDS", 30)
    monkeypatch.setattr(ldap_sync_service, "OUTCOME_WINDOW_SECONDS", 60)
    await directory.seed(2)
    foreign = await _seed_foreign_runs(replica)
    ended_by_postgres = []

    async def stall():
        # The next try is not the one this test is about, and a slow host may not cut it.
        monkeypatch.setattr(ldap_sync_service, "OUTCOME_IDLE_SECONDS", 30)
        async with asyncio.timeout(COORDINATION_TIMEOUT):
            while await observer.session_pids(pooled=True):
                await asyncio.sleep(0.01)
        ended_by_postgres.append(True)

    _success(monkeypatch, end, directory, observer, True)
    end.at["written"] = stall
    await _run_to_its_end(replica, _success)
    assert ended_by_postgres and end.writes == 2
    _assert_outcome(await _own_row(replica, foreign), _success)
    await observer.assert_nothing_left(replica)


async def test_a_write_postgres_answers_slowly_is_not_cut_off_by_the_idle_bound(
    replica, own_database, observer, directory, end, monkeypatch
):
    """The write waits for another session's row lock for longer than the bound. The
    server is at work on it then, not idle, so the one try writes the row."""
    monkeypatch.setattr(ldap_sync_service, "OUTCOME_TRY_SECONDS", 30)
    monkeypatch.setattr(ldap_sync_service, "OUTCOME_WINDOW_SECONDS", 60)
    await directory.seed(1)
    foreign = await _seed_foreign_runs(replica)
    other = _Replica(own_database[1])
    background = []

    async def hold_the_row(locked: asyncio.Event) -> None:
        async with other.engine.begin() as conn:
            await conn.execute(
                select(LdapSyncRun.id).where(LdapSyncRun.id.not_in(foreign)).with_for_update()
            )
            locked.set()
            async with asyncio.timeout(COORDINATION_TIMEOUT):
                while not await observer.waiting_on_a_row(
                    seconds=ldap_sync_service.OUTCOME_IDLE_SECONDS + 0.5
                ):
                    await asyncio.sleep(0.05)

    async def at_the_write() -> None:
        locked = asyncio.Event()
        background.append(asyncio.create_task(hold_the_row(locked)))
        async with asyncio.timeout(COORDINATION_TIMEOUT):
            await locked.wait()

    _clean_end(monkeypatch, end)
    end.at["bounded"] = at_the_write
    try:
        await _run_to_its_end(replica, _success)
        await asyncio.gather(*background)
    finally:
        await other.engine.dispose()
    assert end.writes == 1
    assert (await _own_row(replica, foreign)).status == "success"


async def test_the_idle_bound_holds_for_the_last_write_only(replica, directory, end, monkeypatch):
    """The run's transactions wait for the directory, for minutes if it is slow, so no
    bound is on them; nor is one left on the connection the pool gets back."""
    bound = text("SHOW idle_in_transaction_session_timeout")
    seen: dict[str, list[str]] = {"working": [], "writing": []}
    session = []

    async def during(_name):
        seen["working"].append(await session[0].scalar(bound))

    async def before(db):
        session.append(db)

    async def writing():
        seen["writing"].append(await session[0].scalar(bound))

    await directory.seed(2)
    directory.during = during
    _around_execute_run(monkeypatch, before)
    _clean_end(monkeypatch, end)
    end.at["bounded"] = writing
    await _run_directly(replica)
    assert seen == {"working": ["0"] * 3, "writing": ["3s"]}
    async with replica.sessions() as db:
        assert await db.scalar(bound) == "0"


@pytest.mark.parametrize("character", ["\x00", "\ud800"], ids=["nul", "surrogate"])
async def test_an_error_text_postgres_refuses_does_not_cost_the_run_its_row(
    character, replica, observer, directory, end
):
    """An exception's text can quote what a directory sent; one in the details is JSON,
    which escapes both characters itself."""
    await directory.seed(2)
    foreign = await _seed_foreign_runs(replica)

    async def during(name):
        if name == "group0":
            raise ldap_service.LdapUnavailableError(f"bad {character} detail")
        await end.reached()
        raise RuntimeError(f"bad {character} text")

    directory.during = during
    await _run_directly(replica)
    assert end.writes == 1
    run = await _own_row(replica, foreign)
    assert (run.status, run.error) == ("failed", f"bad \\u{ord(character):04x} text")
    assert run.detail["skipped_groups"][0]["error"] == f"bad {character} detail"
    await observer.assert_nothing_left(replica)


@pytest.mark.parametrize("when", ["before-the-first-try", "between-two-tries", "during-a-try"])
async def test_a_row_the_reaper_ended_first_is_not_changed(
    when, own_database, replica, observer, directory, end, monkeypatch, caplog
):
    """The reap and the run's last write, in each order the reap wins: committed before
    the write, committed between a try that failed and the next one, and not committed
    yet when the write arrives, which then waits for its row lock. (When the write is
    committed first, the reap matches nothing: IAM-RUN-6.)"""
    caplog.set_level(logging.INFO, logger=ldap_sync_service.__name__)
    await directory.seed(2)
    foreign = await _seed_foreign_runs(replica)
    other = _Replica(own_database[1])
    updated, waited_for = asyncio.Event(), asyncio.Event()

    async def reap(*, held: bool) -> int:
        async with other.engine.begin() as conn:
            await conn.execute(
                update(LdapSyncRun.__table__)
                .where(LdapSyncRun.id.not_in(foreign))
                .values(started_at=datetime.now(timezone.utc) - STALE_AGE)
            )
        async with other.sessions() as session:
            if held:
                real_commit = session.commit

                async def commit():
                    updated.set()
                    await waited_for.wait()
                    await real_commit()

                session.commit = commit
            return await ldap_sync_service.reap_stale_running_runs(session)

    async def let_the_reap_commit_once_the_write_waits() -> None:
        while not await observer.waiting_on_a_row():
            await asyncio.sleep(0.01)
        waited_for.set()

    background = []

    async def at_the_write():
        if when == "during-a-try":
            background.append(asyncio.create_task(reap(held=True)))
            await updated.wait()
            background.append(asyncio.create_task(let_the_reap_commit_once_the_write_waits()))
            return
        assert await reap(held=False) == 1
        if when == "between-two-tries":
            raise ConnectionResetError("the first try")

    _success(monkeypatch, end, directory, observer, True)
    end.at["write"] = at_the_write
    try:
        await _run_to_its_end(replica, _success)
        async with asyncio.timeout(COORDINATION_TIMEOUT):
            results = await asyncio.gather(*background)
        assert results == ([1, None] if when == "during-a-try" else [])
    finally:
        await other.engine.dispose()

    run = await _own_row(replica, foreign)
    assert (run.status, run.error) == ("failed", ldap_sync_service.STALE_RUN_ERROR)
    assert (run.members_added, run.detail) == (0, {})
    (ended,) = _logged(caplog, "ldap_sync_run_already_ended")
    assert (ended.levelname, ended.row_status) == ("WARNING", "failed")
    _assert_outcome_logged(ended, run.id, _success)
    (finished,) = _logged(caplog, "ldap_sync_run_finished")
    _assert_outcome_logged(finished, run.id, _success)
    await observer.assert_nothing_left(replica)


async def test_a_run_cancelled_at_any_await_has_its_row_ended_and_its_outcome_logged(
    replica, observer, directory, monkeypatch, caplog
):
    """One cancellation at the first, the second, ... await of execute_run, the last
    write's own awaits included. Before the run is over the row says it was cancelled;
    after, it keeps the outcome the run had. Either way the caller sees the cancellation."""
    caplog.set_level(logging.INFO, logger=ldap_sync_service.__name__)
    await directory.seed(1)
    await _run_directly(replica)  # so the runs below write nothing and have the same awaits
    foreign = await _seed_foreign_runs(replica)
    phase = types.SimpleNamespace(now="working")
    real_finish = ldap_sync_service._finish_run

    async def finish(*args, **kwargs):
        phase.now = "finishing"
        await real_finish(*args, **kwargs)

    monkeypatch.setattr(ldap_sync_service, "_finish_run", finish)
    seen: dict[str, set[tuple[str, str | None]]] = {"working": set(), "finishing": set()}
    position = 0
    while True:
        position += 1
        phase.now, suspensions = "working", []
        caplog.clear()
        await replica.engine.dispose()
        async with replica.sessions() as db:
            run_id = (await ldap_sync_service.create_run(db, "manual")).id
            run = await db.get(LdapSyncRun, run_id)
            cancelled = await _ends_cancelled(
                _cancelled_at(ldap_sync_service.execute_run(db, run), position, suspensions, phase)
            )
        rows = await _whole_rows(replica)
        assert {other: rows[other] for other in foreign} == foreign
        _, status, error = (await _runs(replica))[run_id]
        (finished,) = _logged(caplog, "ldap_sync_run_finished")
        assert (finished.run_id, finished.status) == (str(run_id), status)
        if len(suspensions) < position:
            assert not cancelled and status == "success"
            break
        assert cancelled, f"the cancellation at await {position} was swallowed"
        seen[suspensions[position - 1]].add((status, error))
    assert seen == {
        "working": {("failed", "cancelled during service shutdown")},
        "finishing": {("success", None)},
    }


async def test_an_admin_reads_the_outcome_of_a_run_whose_connection_was_lost_at_its_end(
    replica, observer, directory, end, monkeypatch
):
    """Sync-now and the run read, through the routes the LDAP Sync page calls, and what
    the next run reads from the row: held_passes goes on counting (IAM-SWEEP-10)."""
    admin_id = uuid.uuid4()
    async with replica.sessions() as session:
        session.add(
            User(
                id=admin_id, email="a@test.com", username="a", role=Role.SUPERADMIN, is_active=True
            )
        )
        await session.commit()

    async def request_session():
        async with replica.sessions() as session:
            yield session

    async def unreadable_listing(*, run_holder=None):
        return ldap_service.PresentEmails(set(directory.listed), 1, unidentified_entries=1)

    monkeypatch.setitem(app.dependency_overrides, get_db, request_session)
    await directory.seed(1)
    monkeypatch.setattr(ldap_service, "present_emails", unreadable_listing)
    _clean_end(monkeypatch, end)
    token = create_access_token({"sub": str(admin_id), "role": "superadmin"})
    held_passes = []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        for _ in range(2):
            end.at["end"] = lambda: end.end_the_backend(state="idle in transaction")
            started = await client.post("/admin/ldap-sync/run")
            assert started.status_code == 202, started.text
            await _drain_background()
            end.over()
            run = (await client.get(f"/admin/ldap-sync/runs/{started.json()['run_id']}")).json()
            assert (run["status"], run["error"], run["users_reactivated"]) == (
                "partial",
                None,
                1 if not held_passes else 0,
            )
            assert run["finished_at"] is not None
            (note,) = run["detail"]["sweep"]
            held_passes.append((note["reason"], note["held_passes"]))
    assert held_passes == [("email_unreadable", 1), ("email_unreadable", 2)]
    await observer.assert_nothing_left(replica)
