"""Unit tests for the rolled-back rehearsal session (issues #1017, #1064).

A dry run hands the real per-row create and update path a rehearsal session:
each commit there releases a savepoint, each rollback returns to it, later
work sees earlier commits, and nothing survives the context manager.

The turns of rehearsals (issue #2600) on SQLite, where the queue of the process is the
whole turn; `test_rehearsal_turns_live_pg.py` has the lock between processes. And the end
of a rehearsal with its client.
"""

import asyncio

import anyio
import pytest
from fastapi import HTTPException, Request
from herd_common import rehearsal as rehearsal_module
from herd_common.rehearsal import (
    CLIENT_LEFT_STATUS,
    TURN_NOT_REACHED_DETAIL,
    rehearsal_session,
    while_client_waits,
)
from sqlalchemy import Column, Integer, String, event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base

Base = declarative_base()


class Row(Base):
    __tablename__ = "rehearsal_rows"
    id = Column(Integer, primary_key=True)
    name = Column(String(50), unique=True, nullable=False)


@pytest.fixture
async def session_factory(tmp_path):
    # A file database, so a second connection can prove nothing was committed.
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'r.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _names(factory) -> list[str]:
    async with factory() as other:
        return sorted((await other.execute(select(Row.name))).scalars().all())


async def test_commits_are_visible_inside_and_discarded_after(session_factory):
    async with session_factory() as db:
        db.add(Row(name="kept"))
        await db.commit()
        async with rehearsal_session(db, "tests") as rehearsal:
            rehearsal.add(Row(name="first"))
            await rehearsal.commit()
            # A later step sees the earlier step's committed write.
            seen = (await rehearsal.execute(select(Row.name))).scalars().all()
            assert sorted(seen) == ["first", "kept"]
            rehearsal.add(Row(name="second"))
            await rehearsal.commit()
        assert await _names(session_factory) == ["kept"]
        # The request session is still usable after the rehearsal.
        assert (await db.execute(select(Row.name))).scalars().all() == ["kept"]


async def test_rollback_returns_to_the_last_commit_only(session_factory):
    async with session_factory() as db:
        async with rehearsal_session(db, "tests") as rehearsal:
            rehearsal.add(Row(name="first"))
            await rehearsal.commit()
            rehearsal.add(Row(name="first"))  # a unique violation, as a bad row would raise
            with pytest.raises(IntegrityError):
                await rehearsal.commit()
            await rehearsal.rollback()
            seen = (await rehearsal.execute(select(Row.name))).scalars().all()
            assert seen == ["first"]
        assert await _names(session_factory) == []


async def test_an_exception_inside_still_rolls_everything_back(session_factory):
    async with session_factory() as db:
        with pytest.raises(RuntimeError, match="stop"):
            async with rehearsal_session(db, "tests") as rehearsal:
                rehearsal.add(Row(name="first"))
                await rehearsal.commit()
                raise RuntimeError("stop")
        assert await _names(session_factory) == []


async def test_yields_an_async_session(session_factory):
    async with session_factory() as db:
        async with rehearsal_session(db, "tests") as rehearsal:
            assert isinstance(rehearsal, AsyncSession)
            assert rehearsal is not db


# Turns ---------------------------------------------------------------------------------


class _Order:
    """Rehearsals that say when they begin and end, each held until the test lets it go."""

    def __init__(self, factory):
        self._factory = factory
        self.log: list[str] = []
        self.release: dict[str, asyncio.Event] = {}

    def start(self, name: str, turn: str = "tests") -> asyncio.Task:
        self.release[name] = asyncio.Event()
        return asyncio.create_task(self._run(name, turn))

    async def _run(self, name: str, turn: str) -> None:
        async with self._factory() as db:
            async with rehearsal_session(db, turn) as rehearsal:
                self.log.append(f"{name} begins")
                try:
                    rehearsal.add(Row(name="one name"))
                    await rehearsal.commit()
                    await self.release[name].wait()
                finally:
                    self.log.append(f"{name} ends")

    async def reaches(self, *log: str) -> None:
        async with asyncio.timeout(5):
            while self.log != list(log):
                await asyncio.sleep(0.001)
        await asyncio.sleep(0.02)
        assert self.log == list(log)


@pytest.fixture
def order(session_factory):
    return _Order(session_factory)


async def test_rehearsals_run_one_after_the_other_in_the_order_they_came(order):
    tasks = []
    for name in "abcd":
        tasks.append(order.start(name))
        await asyncio.sleep(0.005)
    log = ["a begins"]
    for name, following in zip("abcd", ["b begins", "c begins", "d begins", None], strict=True):
        await order.reaches(*log)
        order.release[name].set()
        log += [f"{name} ends", *([following] if following else [])]
    await asyncio.gather(*tasks)
    assert order.log == log


async def test_rehearsals_of_different_turns_do_not_wait(session_factory):
    async with session_factory() as one, session_factory() as other:
        async with rehearsal_session(one, "first"):
            async with asyncio.timeout(5):
                async with rehearsal_session(other, "second"):
                    pass


async def test_a_failed_and_a_canceled_rehearsal_give_the_turn_to_the_next(order, session_factory):
    with pytest.raises(RuntimeError, match="stop"):
        async with session_factory() as db:
            async with rehearsal_session(db, "tests"):
                raise RuntimeError("stop")
    at_work, waiting, last = order.start("a"), order.start("b"), order.start("c")
    await order.reaches("a begins")
    for canceled in (waiting, at_work):
        canceled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await canceled
    order.release["c"].set()
    await asyncio.wait_for(last, 5)
    assert order.log == ["a begins", "a ends", "c begins", "c ends"]
    assert await _names(session_factory) == []


async def test_a_turn_that_does_not_come_is_a_409_and_holds_no_connection(
    order, session_factory, monkeypatch
):
    """And the one that gave up has left the queue: the next one's turn comes."""
    at_work = order.start("a")
    await order.reaches("a begins")
    monkeypatch.setattr(rehearsal_module, "REHEARSAL_TURN_SECONDS", 0.05)
    async with session_factory() as db:
        with pytest.raises(HTTPException) as refused:
            async with rehearsal_session(db, "tests"):
                pytest.fail("two rehearsals at once")
        assert not db.in_transaction()
    assert (refused.value.status_code, refused.value.detail) == (409, TURN_NOT_REACHED_DETAIL)
    assert TURN_NOT_REACHED_DETAIL.endswith("Send it again in a minute.")
    order.release["a"].set()
    await at_work
    following = order.start("b")
    order.release["b"].set()
    await asyncio.wait_for(following, 5)


async def test_sqlite_is_asked_for_no_lock(session_factory):
    statements: list[str] = []
    engine = session_factory.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
    async with session_factory() as db:
        async with rehearsal_session(db, "tests"):
            pass
    assert statements == ["BEGIN"]


def test_a_queue_belongs_to_its_event_loop(tmp_path):
    """Each run waits in a queue of its own loop; one lock for all would refuse the second."""

    async def two_at_once():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'loop.db'}")
        factory = async_sessionmaker(engine)

        async def one():
            async with factory() as db, rehearsal_session(db, "tests"):
                await asyncio.sleep(0.01)

        await asyncio.gather(one(), one())
        await engine.dispose()

    asyncio.run(two_at_once())
    asyncio.run(two_at_once())


# The client of a rehearsal -----------------------------------------------------------


class _Client:
    def __init__(self):
        self.gone = asyncio.Event()
        self.request = Request({"type": "http"}, self._receive)
        self._messages = [{"type": "http.request", "body": b"", "more_body": False}]

    async def _receive(self):
        if self._messages:
            return self._messages.pop()
        await self.gone.wait()
        return {"type": "http.disconnect"}


class _Work:
    """Work whose cleanup takes a moment, as a rollback does."""

    def __init__(self):
        self.end = asyncio.Event()
        self.log: list[str] = []

    async def run(self):
        try:
            await self.end.wait()
            return "done"
        finally:
            await asyncio.sleep(0.01)
            self.log.append("cleaned up")


async def test_work_whose_client_waits_ends_as_it_would_alone():
    work = _Work()
    work.end.set()
    assert await while_client_waits(_Client().request, work.run()) == "done"

    async def refused():
        raise HTTPException(status_code=422, detail="no")

    with pytest.raises(HTTPException) as raised:
        await while_client_waits(_Client().request, refused())
    assert (raised.value.status_code, raised.value.detail) == (422, "no")
    assert len(asyncio.all_tasks()) == 1


async def test_work_ends_with_its_client_and_is_cleaned_up_first():
    client, work = _Client(), _Work()
    asyncio.get_running_loop().call_later(0.01, client.gone.set)
    with pytest.raises(HTTPException) as raised:
        await asyncio.wait_for(while_client_waits(client.request, work.run()), 5)
    assert raised.value.status_code == CLIENT_LEFT_STATUS == 499
    assert work.log == ["cleaned up"]
    assert len(asyncio.all_tasks()) == 1


@pytest.mark.parametrize("canceled_by", ["its task", "a scope around it"])
async def test_a_canceled_request_ends_its_work_first(canceled_by):
    """A scope, such as the one of Starlette's middleware, cancels each wait again."""
    work, scope = _Work(), anyio.CancelScope()

    async def request():
        with scope:
            try:
                await while_client_waits(_Client().request, work.run())
            finally:
                work.log.append("the request's cleanup")

    task = asyncio.create_task(request())
    await asyncio.sleep(0.01)
    if canceled_by == "its task":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        scope.cancel()
        await task
    assert work.log == ["cleaned up", "the request's cleanup"]
    assert len(asyncio.all_tasks()) == 1
