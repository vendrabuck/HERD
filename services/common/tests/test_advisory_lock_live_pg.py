"""Real-Postgres coverage for herd_common.advisory_lock (issue #572).

test_advisory_lock.py covers both lock styles against mocked
connections/sessions; every assertion there is about what SQL gets sent, not
whether Postgres actually honors it. This file is the missing other half:
the SQL in session_try_lock/session_unlock/xact_lock has never executed
against a real server in any test (advisory_lock.py's own no-op gate means
SQLite unit tests skip the Postgres branch entirely), so a busted query
(wrong function name, wrong argument shape, a hashtext() collision
assumption that doesn't hold) would pass every existing test and still fail
in production.

Skipped, connecting to nothing, unless HERD_TEST_PG_DSN names a database
(issue #1401: there is no default; the dev stack's Postgres is never assumed),
and skipped with a reason that names the database when the one it names does
not answer. Setting HERD_TEST_PG_REQUIRED=1 turns either skip into an error at
setup with an explicit message, mirroring
services/auth/tests/test_ldap_service_live.py's HERD_TEST_LDAP_REQUIRED
contract. The rule lives in ONE helper, herd_common.pg_live_suite.pg_live_target,
which every *_live_pg.py suite uses.

Env contract:
    HERD_TEST_PG_DSN        SQLAlchemy asyncpg DSN of the database to use, e.g.
                            postgresql+asyncpg://user:pass@host:port/db
                            Unset or empty, or naming a database that
                            does not answer, the suite is skipped.
    HERD_TEST_PG_REQUIRED   "1" (or any value not in ("", "0")) turns either
                            skip into an error.

Any reachable Postgres works: these tests create no tables and touch no
application schema, since advisory locks are server-instance-scoped, not
schema-scoped. They pg_advisory_unlock everything they acquire so a shared
server (e.g. someone else's dev stack) is left clean.
"""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import patch

import pytest
from herd_common.advisory_lock import (
    dedicated_connection,
    session_lock,
    session_lock_held,
    session_try_lock,
    session_unlock,
    xact_lock,
    xact_locks,
)
from herd_common.pg_live_suite import pg_live_target
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn


pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def pg_engine():
    engine = create_async_engine(PG_DSN)
    yield engine
    await engine.dispose()


@pytest.fixture
def lock_key():
    # Unique per test so parallel/rerun test processes never collide on a
    # session-scoped advisory lock left dangling by an earlier crashed run.
    return f"herd-test-advisory-lock-{uuid.uuid4()}"


# ---------------------------------------------------------------------------
# session_try_lock / session_unlock against real Postgres.
# ---------------------------------------------------------------------------


async def test_session_try_lock_first_connection_acquires(pg_engine, lock_key):
    async with pg_engine.connect() as conn:
        acquired = await session_try_lock(conn, lock_key)
        assert acquired is True
        await conn.commit()
        await session_unlock(conn, lock_key)


async def test_session_try_lock_second_connection_same_key_is_busy(pg_engine, lock_key):
    async with pg_engine.connect() as holder:
        acquired = await session_try_lock(holder, lock_key)
        assert acquired is True
        await holder.commit()

        # A second, independent connection (a different session on
        # Postgres's terms) is exactly what _SyncSlot's "replica" branch
        # models: a different process holds the same string key.
        async with pg_engine.connect() as contender:
            acquired_again = await session_try_lock(contender, lock_key)
            assert acquired_again is False
            # Nothing to release on the contender: it never acquired.

        await session_unlock(holder, lock_key)


async def test_session_unlock_releases_so_a_second_connection_can_then_acquire(pg_engine, lock_key):
    async with pg_engine.connect() as holder:
        assert await session_try_lock(holder, lock_key) is True
        await holder.commit()

        async with pg_engine.connect() as contender:
            assert await session_try_lock(contender, lock_key) is False

        await session_unlock(holder, lock_key)

        # Released: a fresh connection can now acquire the same key.
        async with pg_engine.connect() as new_contender:
            assert await session_try_lock(new_contender, lock_key) is True
            await new_contender.commit()
            await session_unlock(new_contender, lock_key)


async def test_session_try_lock_different_keys_do_not_contend(pg_engine, lock_key):
    other_key = f"{lock_key}-other"
    async with pg_engine.connect() as first:
        assert await session_try_lock(first, lock_key) is True
        await first.commit()

        async with pg_engine.connect() as second:
            # A different string key hashes to a different lock id, so this
            # must acquire even while the first key's lock is held.
            assert await session_try_lock(second, other_key) is True
            await second.commit()
            await session_unlock(second, other_key)

        await session_unlock(first, lock_key)


async def test_session_lock_waits_for_the_holder_then_acquires(pg_engine, lock_key):
    """session_lock (issue #1349) blocks while another session holds the key, and
    holds it itself once that session releases: session_try_lock agrees both ways."""
    async with pg_engine.connect() as holder:
        assert await session_try_lock(holder, lock_key) is True
        await holder.commit()
        async with pg_engine.connect() as waiter:
            waiting = asyncio.create_task(session_lock(waiter, lock_key))
            # The waiter's backend shows a wait on an advisory lock.
            async with pg_engine.connect() as probe:
                for _ in range(600):
                    ungranted = await probe.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE wait_event_type = 'Lock' AND wait_event = 'advisory' "
                            "AND query = 'SELECT pg_advisory_lock(hashtext($1))'"
                        )
                    )
                    if ungranted:
                        break
                    await asyncio.sleep(0.05)
                assert ungranted == 1, "session_lock did not wait on the held key"
            assert not waiting.done()
            await session_unlock(holder, lock_key)
            await holder.commit()
            await asyncio.wait_for(waiting, timeout=60)
            await waiter.commit()
            async with pg_engine.connect() as third:
                assert await session_try_lock(third, lock_key) is False
            await session_unlock(waiter, lock_key)
            await waiter.commit()


# ---------------------------------------------------------------------------
# xact_lock smoke test: transaction-scoped, auto-releases on commit.
# ---------------------------------------------------------------------------


async def test_xact_lock_acquires_inside_a_transaction_and_releases_on_commit(pg_engine):
    session_factory = async_sessionmaker(pg_engine, expire_on_commit=False)
    numeric_key = int(uuid.uuid4().int % (2**62))

    session: AsyncSession
    async with session_factory() as session:
        await xact_lock(session, numeric_key)
        # Held inside the still-open transaction: a concurrent blocking
        # acquire of the SAME key from another connection must not
        # complete until this session commits. pg_try_advisory_xact_lock
        # (the non-blocking sibling) lets us observe that without actually
        # blocking the test.
        async with pg_engine.connect() as other:
            result = await other.execute(
                text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": numeric_key}
            )
            assert result.scalar_one() is False
            await other.rollback()

        await session.commit()

    # Transaction ended: pg_advisory_xact_lock auto-released the key, so a
    # fresh connection can now acquire it.
    async with pg_engine.connect() as other:
        result = await other.execute(
            text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": numeric_key}
        )
        assert result.scalar_one() is True
        await other.rollback()


async def test_xact_locks_waits_for_each_key_before_it_takes_the_next(pg_engine):
    """The order two callers whose sets cross rely on: with the third of five keys held
    elsewhere, the waiter has the first two and neither of the last two. The keys are given
    out of numeric order, so the order is the caller's."""
    base = int(uuid.uuid4().int % (2**61))
    keys = [base + offset for offset in (4, 0, 3, 1, 2)]
    sessions = async_sessionmaker(pg_engine, expire_on_commit=False)

    async def free() -> list[bool]:
        async with pg_engine.connect() as other:
            got = [
                (
                    await other.execute(
                        text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": key}
                    )
                ).scalar_one()
                for key in keys
            ]
            await other.rollback()
        return got

    async with sessions() as holder, sessions() as waiter:
        await xact_lock(holder, keys[2])
        pid = (await waiter.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        waits = asyncio.create_task(xact_locks(waiter, keys))
        async with asyncio.timeout(20):
            while True:
                async with pg_engine.connect() as other:
                    event = await other.execute(
                        text("SELECT wait_event FROM pg_stat_activity WHERE pid = :pid"),
                        {"pid": pid},
                    )
                    if event.scalar_one() == "advisory":
                        break
                await asyncio.sleep(0.02)
        assert await free() == [False, False, False, True, True]
        await holder.commit()
        await waits
        assert await free() == [False] * 5
        await waiter.commit()
    assert await free() == [True] * 5


# ---------------------------------------------------------------------------
# session_lock_held (issue #2115): this backend, this key, granted.
# ---------------------------------------------------------------------------


async def _keys_by_hash_sign(engine) -> dict[str, str]:
    """One key whose hashtext() is negative and one whose is positive: pg_locks shows
    the widened bigint's high half in classid, all ones for a negative hash."""
    found: dict[str, str] = {}
    async with engine.connect() as conn:
        for i in range(200):
            key = f"herd-test-held-{uuid.uuid4()}-{i}"
            sign = (
                "negative"
                if await conn.scalar(text("SELECT hashtext(:k) < 0"), {"k": key})
                else "positive"
            )
            found.setdefault(sign, key)
            if len(found) == 2:
                return found
    raise AssertionError("no key of each hash sign in 200 tries")


@pytest.mark.parametrize("sign", ["negative", "positive"])
async def test_session_lock_held_follows_the_lock_on_this_backend_only(pg_engine, sign):
    key = (await _keys_by_hash_sign(pg_engine))[sign]
    async with pg_engine.connect() as holder, pg_engine.connect() as other:
        assert await session_lock_held(holder, key) is False
        await session_lock(holder, key)
        await holder.commit()
        assert await session_lock_held(holder, key) is True
        assert await session_lock_held(holder, key + "-other") is False, "another key"
        assert await session_lock_held(other, key) is False, "another backend holds it"
        await session_unlock(holder, key)
        await holder.commit()
        assert await session_lock_held(holder, key) is False
        assert await session_try_lock(other, key) is True
        await other.commit()
        assert await session_lock_held(other, key) is True
        await session_unlock(other, key)
        await other.commit()


async def test_session_lock_held_raises_once_the_backend_is_terminated(pg_engine, lock_key):
    async with pg_engine.connect() as holder:
        await session_lock(holder, lock_key)
        await holder.commit()
        pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        async with pg_engine.connect() as admin:
            assert await admin.scalar(text("SELECT pg_terminate_backend(:p)"), {"p": pid})
            await admin.commit()
        with pytest.raises(Exception):  # noqa: B017 - whatever the driver raises
            await session_lock_held(holder, lock_key)
        await holder.invalidate()
    async with pg_engine.connect() as other:
        assert await session_try_lock(other, lock_key) is True, "Postgres released it"
        await other.commit()
        await session_unlock(other, lock_key)
        await other.commit()


# ---------------------------------------------------------------------------
# dedicated_connection (issue #2115): outside the pool, AUTOCOMMIT, ended at exit.
# ---------------------------------------------------------------------------

COORDINATION_TIMEOUT = 10


async def _backend_alive(engine, pid: int) -> bool:
    async with engine.connect() as probe:
        return bool(
            await probe.scalar(
                text("SELECT count(*) FROM pg_stat_activity WHERE pid = :p"), {"p": pid}
            )
        )


async def _until_backend_gone(engine, pid: int) -> None:
    """Postgres ends a session after its client goes; bounded, fails when it expires."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + COORDINATION_TIMEOUT
    while loop.time() < deadline:
        if not await _backend_alive(engine, pid):
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"backend {pid} is still alive")


async def _lock_is_free(engine, key: str) -> bool:
    async with engine.connect() as probe:
        free = await session_try_lock(probe, key)
        await probe.commit()
        if free:
            await session_unlock(probe, key)
            await probe.commit()
        return free


@pytest.fixture
async def pooled_engine():
    engine = create_async_engine(PG_DSN, pool_size=1, max_overflow=0, pool_timeout=5)
    yield engine
    await engine.dispose()


async def test_a_dedicated_connection_takes_no_pool_slot_and_holds_no_transaction(
    pooled_engine, lock_key
):
    async with dedicated_connection(pooled_engine) as conn:
        await session_lock(conn, lock_key)
        pid = await conn.scalar(text("SELECT pg_backend_pid()"))
        assert pooled_engine.pool.checkedout() == 0, "the pool's only slot stays free"
        async with pooled_engine.connect() as pooled:
            assert await pooled.scalar(text("SELECT pg_backend_pid()")) != pid
            state = await pooled.scalar(
                text("SELECT state FROM pg_stat_activity WHERE pid = :p"), {"p": pid}
            )
            assert state == "idle", "AUTOCOMMIT: no transaction stays open after the lock"
        assert await session_lock_held(conn, lock_key) is True
        await session_unlock(conn, lock_key)


async def test_a_dedicated_connection_is_closed_when_its_block_ends(pooled_engine, lock_key):
    async with dedicated_connection(pooled_engine) as conn:
        pid = await conn.scalar(text("SELECT pg_backend_pid()"))
        await session_lock(conn, lock_key)
    await _until_backend_gone(pooled_engine, pid)
    assert await _lock_is_free(pooled_engine, lock_key), "closing it ended the session lock"


async def test_a_block_that_raises_ends_the_session_and_its_lock(pooled_engine, lock_key):
    with pytest.raises(RuntimeError, match="the pass failed"):
        async with dedicated_connection(pooled_engine) as conn:
            pid = await conn.scalar(text("SELECT pg_backend_pid()"))
            await session_lock(conn, lock_key)
            raise RuntimeError("the pass failed")
    await _until_backend_gone(pooled_engine, pid)
    assert await _lock_is_free(pooled_engine, lock_key)


async def test_a_close_that_raises_is_followed_by_an_invalidate_that_ends_the_session(
    pooled_engine, lock_key
):
    """The invalidate is the only thing that ends the session here: the close raises
    (as a cancellation arriving during it would) every time it is called."""
    from sqlalchemy.ext.asyncio import AsyncConnection

    async def _close_fails(self):
        raise RuntimeError("close interrupted")

    closing = patch.object(AsyncConnection, "close", _close_fails)
    try:
        with pytest.raises(RuntimeError, match="close interrupted"):
            async with dedicated_connection(pooled_engine) as conn:
                pid = await conn.scalar(text("SELECT pg_backend_pid()"))
                await session_lock(conn, lock_key)
                closing.start()
    finally:
        closing.stop()
    await _until_backend_gone(pooled_engine, pid)
    assert await _lock_is_free(pooled_engine, lock_key)
