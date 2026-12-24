"""Postgres-live proof that the registry refresh pulls polls closer beside other writers
of the same health rows (issue #2276, OPS-POLL-17).

Invariant: the refresh never waits for a row lock and never moves a poll later, so a
booking that holds a row neither delays it nor deadlocks with it, and what a booking
wrote stands; the row it skipped is taken at the next refresh.

tests/test_health_shortened_interval.py has the rule itself on SQLite, which ignores FOR
UPDATE. Here, on Postgres:

  - a booking holds one of the rows with its update uncommitted: the refresh ends while
    it is held, with the other rows pulled;
  - a booking, or a claim, commits between the refresh's read and its lock: the refresh
    judges the row as it is then;
  - refreshes of two pollers and bookings that update the same rows in other orders, at
    once, over many rounds: no error, no poll moved later, every row in place after the
    next calm refresh;
  - the refresh step before this one fails and leaves its transaction aborted;
  - more rows than one chunk.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema
of its own (`herd_common.pg_live_suite.scratch_schema`), so no service, relay, or poller
reads a row of it. It already holds other devices' rows, registered and not, near,
claimed, and in backoff, asserted unchanged. The pollers' clock is the test's, and no
sleep decides an outcome; WAIT_SECONDS only bounds a wait that would otherwise never
end.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import logging
import random
import uuid
from datetime import datetime, timedelta

import httpx
import pytest
from app.config import settings
from app.database import Base
from app.models.device_health_status import DeviceHealthStatus
from app.services.health_scheduler import CLAIM_WINDOW, TIER_IN_USE
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import event, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.sql.dml import Update
from sqlalchemy.sql.selectable import Select

from tests._health_pollers import DAY_SECONDS, START, TOKEN, Clock, FakeInventory, Poller

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


WAIT_SECONDS = 30.0
REFRESH = timedelta(seconds=300)
DAY = timedelta(seconds=DAY_SECONDS)
MINUTE = timedelta(seconds=60)


def _engine(schema: str):
    return create_async_engine(
        PG_DSN,
        connect_args={"server_settings": {"search_path": schema, "lock_timeout": "5s"}},
    )


class _World:
    """A scratch schema holding other devices' health rows, and inventory."""

    def __init__(self, schema_name: str, inventory: FakeInventory):
        self.engine = _engine(schema_name)
        self.sf = async_sessionmaker(self.engine, expire_on_commit=False)
        self.inventory = inventory
        self.starts: list = []

    def poller(self, sf=None) -> Poller:
        return Poller(sf or self.sf, self.starts)

    async def refresh(self, poller: Poller) -> None:
        """The refresh of a tick alone, on a session of its own as in `run_tick`."""
        poller.module._registry_last_refresh = None
        async with poller.sf() as db, httpx.AsyncClient() as client:
            await poller.module._refresh_registry_if_due(client, Clock.current, db)

    async def add(self, *times: datetime, interval: int | None, **values) -> list[uuid.UUID]:
        ids = [uuid.uuid4() for _ in times]
        async with self.sf() as s:
            s.add_all(
                DeviceHealthStatus(device_id=d, next_poll_at=at, **values)
                for d, at in zip(ids, times, strict=True)
            )
            await s.commit()
        self.inventory.intervals.update(dict.fromkeys(ids, interval))
        return ids

    async def rows(self) -> dict[uuid.UUID, tuple]:
        async with self.sf() as s:
            found = (await s.execute(select(DeviceHealthStatus))).scalars().all()
        return {
            r.device_id: (
                r.next_poll_at,
                r.poll_tier,
                r.claimed_until,
                r.consecutive_failures,
                r.updated_at,
            )
            for r in found
        }

    async def next_polls(self, ids) -> list[datetime]:
        rows = await self.rows()
        return [rows[d][0] for d in ids]


def _booking(device_id: uuid.UUID, **values):
    return (
        update(DeviceHealthStatus)
        .where(DeviceHealthStatus.device_id == device_id)
        .values(poll_tier=TIER_IN_USE, **values)
    )


@pytest.fixture
async def world(monkeypatch):
    inventory = FakeInventory()
    async with scratch_schema(PG_DSN, Base.metadata, "shortened") as schema:
        world = _World(schema, inventory)
        await assert_connected_schema(world.engine, schema)
        inventory.patch(monkeypatch)
        monkeypatch.setattr(settings, "internal_api_token", TOKEN)
        monkeypatch.setattr(settings, "health_poll_registry_refresh_seconds", REFRESH.seconds)
        monkeypatch.setattr(settings, "health_poll_in_use_interval_seconds", 0)
        monkeypatch.setattr(settings, "health_poll_idle_interval_seconds", 0)
        Clock.current = START
        claim = START + CLAIM_WINDOW
        await world.add(START + DAY, START + MINUTE, interval=DAY_SECONDS)
        await world.add(claim, interval=30, claimed_until=claim)
        await world.add(START + timedelta(seconds=250), interval=60, consecutive_failures=5)
        await world.add(START + REFRESH, interval=None)
        before = await world.rows()
        try:
            yield world
            rows = await world.rows()
            assert {d: rows.get(d) for d in before} == before
        finally:
            await world.engine.dispose()


@pytest.mark.parametrize("pulls", [True, False], ids=["moves_the_poll", "keeps_the_time"])
async def test_a_refresh_never_waits_for_a_booking_that_holds_a_row(world, caplog, pulls):
    """The booking commits only after the refresh has ended, so any step of the refresh
    that waited for its row would run into the lock timeout and log an error."""
    first, held, last = ids = await world.add(*[START + DAY] * 3, interval=60)
    booked = START + (timedelta(seconds=45) if pulls else DAY)
    poller = world.poller()
    async with world.sf() as booking:
        await booking.execute(_booking(held, next_poll_at=booked))
        with caplog.at_level(logging.WARNING):
            await asyncio.wait_for(world.refresh(poller), WAIT_SECONDS)
        assert caplog.records == []
        assert await world.next_polls(ids) == [START + MINUTE, START + DAY, START + MINUTE]
        await booking.commit()
    assert (await world.rows())[held][:2] == (booked, TIER_IN_USE)

    await world.refresh(poller)
    assert await world.next_polls(ids) == [START + MINUTE, min(booked, START + MINUTE)] + [
        START + MINUTE
    ]
    assert (await world.rows())[held][1] == TIER_IN_USE


def _hooked(world: _World, matches, hook):
    """A session factory that awaits `hook(session)` before the first statement that
    `matches`; the hook's answer, when not None, is run in the statement's place."""
    seen = []

    class _Session(AsyncSession):
        async def execute(self, statement, *args, **kwargs):
            if not seen and matches(statement):
                seen.append(statement)
                instead = await hook()
                statement = statement if instead is None else instead
            return await super().execute(statement, *args, **kwargs)

    return async_sessionmaker(world.engine, expire_on_commit=False, class_=_Session), seen


def _locks(statement) -> bool:
    return isinstance(statement, Select) and statement._for_update_arg is not None


@pytest.mark.parametrize("writer", ["booking", "claim", "removal"])
async def test_a_row_another_writer_changed_after_the_read_is_judged_as_it_is(world, writer):
    """Between the refresh's read without a lock and its locking read the other writer
    commits. The time it wrote stands, though the first read found the row too far."""
    changed, other = await world.add(START + DAY, START + DAY, interval=60)
    claim = START + CLAIM_WINDOW
    written = {
        "booking": {"next_poll_at": START + timedelta(seconds=45)},
        "claim": {"next_poll_at": claim, "claimed_until": claim},
        "removal": None,
    }[writer]

    async def _commit():
        async with world.sf() as s:
            if written is None:
                await s.delete(await s.get(DeviceHealthStatus, changed))
            else:
                await s.execute(_booking(changed, **written))
            await s.commit()

    sf, seen = _hooked(world, _locks, _commit)
    await world.refresh(world.poller(sf))

    assert seen
    rows = await world.rows()
    assert rows[other][0] == START + MINUTE
    if written is None:
        assert changed not in rows
    else:
        assert rows[changed][0] == written["next_poll_at"]


async def test_the_step_before_that_fails_in_the_database_does_not_stop_the_pull(world, caplog):
    """The refresh makes the rows outside the registry due first. When Postgres refuses
    that, the transaction is aborted and every statement in it fails; the pull starts a
    new one."""
    (gone,) = await world.add(START + DAY, interval=None)
    (device,) = await world.add(START + DAY, interval=60)

    async def _refused():
        return text("SELECT 1 / 0")

    sf, seen = _hooked(world, lambda s: isinstance(s, Update), _refused)
    with caplog.at_level(logging.ERROR):
        await world.refresh(world.poller(sf))

    assert seen
    (record,) = caplog.records
    assert (record.action, record.error_class) == ("health_rows_not_made_due", "DataError")
    assert await world.next_polls([gone, device]) == [START + DAY, START + MINUTE]


async def test_refreshes_and_bookings_at_once_never_deadlock_and_move_no_poll_later(world, caplog):
    """Ten rounds of forty rows a day away. Two pollers refresh while four bookings each
    update ten rows in one transaction, in an order of their own; every other booking
    pulls the poll to 45 s. A deadlock would be an error of the booking, which the
    gather raises, or of a refresh, which it logs."""
    rng = random.Random(2276)
    pollers = [world.poller(), world.poller()]
    with caplog.at_level(logging.ERROR):
        for _ in range(10):
            ids = await world.add(*[START + DAY] * 40, interval=60)
            order = rng.sample(ids, len(ids))

            async def _book(mine, values):
                async with world.sf() as s:
                    for device_id in mine:
                        await s.execute(_booking(device_id, **values))
                    await s.commit()

            pulled = {"next_poll_at": START + timedelta(seconds=45)}
            bookings = [_book(order[n::4], pulled if n % 2 else {}) for n in range(4)]
            await asyncio.wait_for(
                asyncio.gather(*(world.refresh(p) for p in pollers), *bookings), WAIT_SECONDS
            )
            await world.refresh(pollers[0])

            rows = await world.rows()
            assert {rows[d][1] for d in ids} == {TIER_IN_USE}
            for n in range(4):
                limit = START + (timedelta(seconds=45) if n % 2 else MINUTE)
                assert {rows[d][0] for d in order[n::4]} == {limit}
    assert caplog.records == []


async def test_more_rows_than_one_chunk_are_pulled_in_one_refresh(world):
    """In transactions of 500 rows at most, so a booking never waits for the locks of a
    whole fleet."""
    ids = await world.add(*[START + DAY] * 1201, interval=60)
    seen: list = []

    def _updates(_conn, _cursor, statement, parameters, *_rest):
        if statement.startswith("UPDATE"):
            seen.append(len(parameters))

    def _commits(_conn):
        seen.append("commit")

    engine = world.engine.sync_engine
    event.listen(engine, "before_cursor_execute", _updates)
    event.listen(engine, "commit", _commits)
    try:
        await world.refresh(world.poller())
    finally:
        event.remove(engine, "before_cursor_execute", _updates)
        event.remove(engine, "commit", _commits)
    assert seen == [500, "commit", 500, "commit", 201, "commit"]
    assert set(await world.next_polls(ids)) == {START + MINUTE}


async def test_a_refresh_during_a_poll_leaves_the_device_to_it(world):
    """The claim as the poller writes it, read back by a peer over another connection."""
    (device,) = await world.add(START, interval=DAY_SECONDS)
    slow, peer = world.poller(), world.poller()

    async def _meanwhile(_device_id):
        world.inventory.intervals[device] = 30
        await world.refresh(peer)
        row = (await world.rows())[device]
        assert (row[0], row[2]) == (START + CLAIM_WINDOW, START + CLAIM_WINDOW)

    slow.during_poll = _meanwhile
    await slow.tick()
    assert (await world.rows())[device][:3:2] == (START + DAY, None)
    await world.refresh(peer)
    assert await world.next_polls([device]) == [START + timedelta(seconds=30)]
