"""Postgres-live proof of the turn between the processes of one service (issue #2600):
the advisory lock that `herd_common.rehearsal.rehearsal_session` takes in the rehearsal's
own transaction. `test_rehearsal.py` has the queue within a process.

Each rehearsal here waits in a queue of its own, as in a process of its own, and one test
has a real second process, killed while it holds the turn. Every test uses a turn of its
own name, so it waits for nothing else on the server.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). No table is made or read.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
import uuid

import pytest
from fastapi import HTTPException
from herd_common import rehearsal as rehearsal_module
from herd_common.pg_live_suite import pg_live_target
from herd_common.rehearsal import TURN_NOT_REACHED_DETAIL, rehearsal_session, turn_key
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

RACE_ROUNDS = 20
# The queue of this process, which the fixture below takes away from the other tests.
_process_queue = rehearsal_module._queue


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture(autouse=True)
def a_process_each(monkeypatch):
    monkeypatch.setattr(rehearsal_module, "_queue", lambda turn: asyncio.Lock())


@pytest.fixture
async def sessions():
    engine = create_async_engine(PG_DSN, connect_args={"server_settings": {"lock_timeout": "7s"}})
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def turn():
    return f"test-{uuid.uuid4()}"


async def _locks(sessions, turn: str) -> list[bool]:
    """Whether each request for the turn's lock on the server is granted."""
    key = turn_key(turn)
    async with sessions() as db:
        rows = await db.execute(
            text(
                "SELECT granted FROM pg_locks WHERE locktype = 'advisory' AND objsubid = 1 "
                "AND classid::bigint = :high AND objid::bigint = :low ORDER BY granted DESC"
            ),
            {"high": key >> 32, "low": key & 0xFFFFFFFF},
        )
        return list(rows.scalars())


async def _until_locks_are(sessions, turn: str, expected: list[bool]) -> None:
    async with asyncio.timeout(20):
        while await _locks(sessions, turn) != expected:
            await asyncio.sleep(0.005)


async def _rehearse(sessions, turn: str, work=None) -> None:
    async with sessions() as db:
        async with rehearsal_session(db, turn) as rehearsal:
            await rehearsal.execute(text("SELECT 1"))
            await rehearsal.commit()
            if work is not None:
                await work(rehearsal)


async def test_rehearsals_of_several_processes_never_overlap(sessions, turn):
    at_work, most = 0, 0

    async def work(rehearsal):
        nonlocal at_work, most
        at_work += 1
        most = max(most, at_work)
        await rehearsal.execute(text("SELECT 1"))
        at_work -= 1

    for _ in range(RACE_ROUNDS):
        await asyncio.gather(*(_rehearse(sessions, turn, work) for _ in range(6)))
    assert most == 1
    assert await _locks(sessions, turn) == []


async def test_a_rehearsal_that_fails_or_is_canceled_leaves_no_lock(sessions, turn):
    async def fail(rehearsal):
        assert await _locks(sessions, turn) == [True]
        raise RuntimeError("stop")

    async def hang(rehearsal):
        await asyncio.Event().wait()

    with pytest.raises(RuntimeError, match="stop"):
        await _rehearse(sessions, turn, fail)
    assert await _locks(sessions, turn) == []

    at_work = asyncio.create_task(_rehearse(sessions, turn, hang))
    await _until_locks_are(sessions, turn, [True])
    waiting = asyncio.create_task(_rehearse(sessions, turn))
    await _until_locks_are(sessions, turn, [True, False])
    for canceled, left in ((waiting, [True]), (at_work, [])):
        canceled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await canceled
        await _until_locks_are(sessions, turn, left)


async def test_a_lost_connection_and_a_refused_row_keep_or_free_the_turn(sessions, turn):
    """A statement the database refuses does not end the turn, and a lost connection
    does: the lock is the transaction's."""

    async def refused_then_lost(rehearsal):
        with pytest.raises(DBAPIError):
            await rehearsal.execute(text("SELECT 1/0"))
        await rehearsal.rollback()
        assert await _locks(sessions, turn) == [True]
        pid = await rehearsal.scalar(text("SELECT pg_backend_pid()"))
        async with sessions() as other:
            await other.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
        await _until_locks_are(sessions, turn, [])
        with pytest.raises(DBAPIError):
            await rehearsal.execute(text("SELECT 1"))

    await asyncio.wait_for(_rehearse(sessions, turn, refused_then_lost), 20)
    await asyncio.wait_for(_rehearse(sessions, turn), 5)


_HOLDER = """
import asyncio, sys
from herd_common.rehearsal import rehearsal_session
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

async def hold():
    async with AsyncSession(create_async_engine(sys.argv[1])) as db:
        async with rehearsal_session(db, sys.argv[2]):
            await asyncio.Event().wait()

asyncio.run(hold())
"""


async def test_a_process_killed_with_the_turn_gives_it_back(sessions, turn):
    holder = await asyncio.create_subprocess_exec(sys.executable, "-c", _HOLDER, PG_DSN, turn)
    try:
        await _until_locks_are(sessions, turn, [True])
        waiting = asyncio.create_task(_rehearse(sessions, turn))
        await _until_locks_are(sessions, turn, [True, False])
    finally:
        os.kill(holder.pid, signal.SIGKILL)
        await holder.wait()
    await asyncio.wait_for(waiting, 5)
    assert await _locks(sessions, turn) == []


async def test_the_bound_is_for_the_turn_and_not_for_the_rows(sessions, turn, monkeypatch):
    """A rehearsal that waits past the bound is refused and waits no more; the rows of one
    that got its turn keep the `lock_timeout` of their connection."""
    seen = []

    async def read_bound(rehearsal):
        seen.append(await rehearsal.scalar(text("SELECT current_setting('lock_timeout')")))

    await _rehearse(sessions, turn, read_bound)
    assert seen == ["7s"]

    async with sessions() as holder:
        await holder.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": turn_key(turn)})
        monkeypatch.setattr(rehearsal_module, "REHEARSAL_TURN_SECONDS", 0.3)
        begun = time.monotonic()
        async with sessions() as db:
            with pytest.raises(HTTPException) as refused:
                async with rehearsal_session(db, turn):
                    pytest.fail("two rehearsals at once")
            assert not db.in_transaction()
        assert (refused.value.status_code, refused.value.detail) == (409, TURN_NOT_REACHED_DETAIL)
        assert time.monotonic() - begun >= 0.25
        assert await _locks(sessions, turn) == [True]


async def test_a_connection_lost_while_it_waits_is_no_turn_not_reached(sessions, turn):
    """Only the bound is answered with the 409; any other failure stays what it is."""
    async with sessions() as holder:
        await holder.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": turn_key(turn)})
        waiting = asyncio.create_task(_rehearse(sessions, turn))
        await _until_locks_are(sessions, turn, [True, False])
        await holder.execute(
            text(
                "SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype = 'advisory' "
                "AND NOT granted AND objid::bigint = :low AND classid::bigint = :high"
            ),
            {"low": turn_key(turn) & 0xFFFFFFFF, "high": turn_key(turn) >> 32},
        )
        with pytest.raises(DBAPIError):
            await asyncio.wait_for(waiting, 20)


async def test_the_wait_in_the_queue_counts_for_the_bound(sessions, turn, monkeypatch):
    """What the queue took of the bound is not given again to the wait for the lock."""
    monkeypatch.setattr(rehearsal_module, "_queue", _process_queue)
    monkeypatch.setattr(rehearsal_module, "REHEARSAL_TURN_SECONDS", 30)
    bounds = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "set_config" in statement:
            bounds.append(parameters[0])

    event.listen(sessions.kw["bind"].sync_engine, "before_cursor_execute", record)
    queue = _process_queue(turn)
    await queue.acquire()
    waiting = asyncio.create_task(_rehearse(sessions, turn))
    await asyncio.sleep(0.5)
    queue.release()
    await asyncio.wait_for(waiting, 20)
    bound, rows = bounds
    assert rows == "7s"
    assert 1 <= int(bound.removesuffix("ms")) <= 29_600


async def test_another_service_does_not_wait(sessions, turn):
    async def other_service(rehearsal):
        await asyncio.wait_for(_rehearse(sessions, f"{turn} of another service"), 5)

    await _rehearse(sessions, turn, other_service)
