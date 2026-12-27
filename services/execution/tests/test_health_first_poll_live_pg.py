"""Postgres-live proof that a device's first health poll does not wait for a registry
read, with several pollers over one table (issue #2216, OPS-POLL-4).

Invariant: no poller puts off the row of a device that has a poll interval as one
outside its registry, so each first poll starts within the ticks OPS-POLL-4 states,
whatever other writer meets the tick; and no device is polled twice, no row is lost.

tests/test_health_first_poll.py runs the issue's cases on SQLite, where one connection
cannot make two writers contend for a row. Here they run on Postgres, and:

  - two pollers tick at once, each with a registry, a scheduler module, and an engine
    of its own, one of them never having read a registry that lists the new devices;
  - a tick gives a row its due time back while a booking holds the row: it is seen
    waiting in pg_stat_activity, and once the booking commits the row is due, the
    booking's tier kept, whether or not the booking moved the poll;
  - a tick that gives due times back never deadlocks with a booking that updates the
    same rows in another order: it holds the lock of one row at a time;
  - no row lock is held while inventory is asked.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema
of its own, created and committed for the test and dropped after, whose tables are built
from the models and which already holds other devices' rows, registered and not due,
asserted unchanged. The pollers' clock is the test's, so no wall-clock time decides an
outcome; WAIT_SECONDS only bounds a wait that would otherwise never end.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta

import pytest
from app.config import settings
from app.database import Base
from app.models.device_health_status import DeviceHealthStatus
from app.services.health_scheduler import TIER_IDLE, TIER_IN_USE
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._health_pollers import (
    DAY_SECONDS,
    START,
    TOKEN,
    Clock,
    FakeInventory,
    Poller,
    one_poller_and_a_booking,
    two_pollers_and_new_devices,
)

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


EXECUTION_SCHEMA = "execution"
WAIT_SECONDS = 30.0
REFRESH = timedelta(seconds=300)


def _engine(schema: str, application_name: str = "herd_first_poll"):
    return create_async_engine(
        PG_DSN,
        connect_args={
            "server_settings": {
                "search_path": schema,
                "lock_timeout": "30s",
                "application_name": application_name,
            }
        },
    )


class _World:
    """A scratch schema holding other devices' health rows, and inventory."""

    def __init__(self, schema_name: str, inventory: FakeInventory):
        self.schema_name = schema_name
        # The schema is this test's alone, so no other copy of the suite on the same
        # server has a session of this name (pg_stat_activity shows them all).
        self.ticker_name = f"herd_fp_ticker_{schema_name}"
        self.inventory = inventory
        self.engines: list = []
        self.sf = self.session_factory()
        self.starts: list = []

    def session_factory(self, application_name: str = "herd_first_poll"):
        """Sessions on an engine of their own, so a lock wait of theirs has a name."""
        self.engines.append(_engine(self.schema_name, application_name))
        return async_sessionmaker(self.engines[-1], expire_on_commit=False)

    def poller(self, application_name: str = "herd_first_poll") -> Poller:
        return Poller(self.session_factory(application_name), self.starts)

    async def add(self, times: list[datetime], *, interval: int | None) -> list[uuid.UUID]:
        ids = [uuid.uuid4() for _ in times]
        async with self.sf() as s:
            s.add_all(
                DeviceHealthStatus(device_id=d, next_poll_at=at)
                for d, at in zip(ids, times, strict=True)
            )
            await s.commit()
        self.inventory.intervals.update(dict.fromkeys(ids, interval))
        return ids

    async def rows(self) -> dict[uuid.UUID, tuple]:
        async with self.sf() as s:
            found = (await s.execute(select(DeviceHealthStatus))).scalars().all()
        return {
            r.device_id: (r.last_status, r.poll_tier, r.next_poll_at, r.last_polled_at)
            for r in found
        }


@pytest.fixture
async def world(monkeypatch):
    schema = f"first_poll_{uuid.uuid4().hex[:12]}"
    execution = _engine(EXECUTION_SCHEMA)
    await assert_connected_schema(execution, EXECUTION_SCHEMA)
    async with execution.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    inventory = FakeInventory()
    world = _World(schema, inventory)
    try:
        await assert_connected_schema(world.engines[0], schema)
        async with world.engines[0].begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        inventory.patch(monkeypatch)
        monkeypatch.setattr(settings, "internal_api_token", TOKEN)
        monkeypatch.setattr(settings, "health_poll_registry_refresh_seconds", REFRESH.seconds)
        monkeypatch.setattr(settings, "health_poll_batch_size", 10)
        monkeypatch.setattr(settings, "health_poll_max_concurrency", 1)
        monkeypatch.setattr(settings, "health_poll_in_use_interval_seconds", 0)
        monkeypatch.setattr(settings, "health_poll_idle_interval_seconds", 0)
        Clock.current = START
        # Polled before, not due in any test, and not further away than the interval
        # (OPS-POLL-17).
        others = await world.add(
            [START + timedelta(days=1, hours=-n) for n in range(4)], interval=DAY_SECONDS
        )
        async with world.sf() as s:
            await s.execute(update(DeviceHealthStatus).values(last_polled_at=START))
            await s.execute(
                update(DeviceHealthStatus)
                .where(DeviceHealthStatus.device_id.in_(others[2:]))
                .values(last_status="UNREACHABLE", consecutive_failures=2)
            )
            await s.commit()
        before = await world.rows()
        yield world
        rows = await world.rows()
        assert {d: rows.get(d) for d in others} == before
    finally:
        for engine in world.engines:
            await engine.dispose()
        async with execution.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await execution.dispose()


async def _seen_waiting(world: _World, task: asyncio.Task) -> None:
    """Return once this test's ticker waits on a lock; fail when it ends or never waits."""
    async with asyncio.timeout(WAIT_SECONDS), world.sf() as s:
        while not await s.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE application_name = :name AND wait_event_type = 'Lock'"
            ),
            {"name": world.ticker_name},
        ):
            assert not task.done(), "the writer ended without waiting on the row lock"
            await s.rollback()
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("new", [3, 200, 700], ids=["below_batch", "above_batch", "above_500"])
async def test_a_second_poller_with_an_older_registry_makes_no_first_poll_late(
    world, monkeypatch, new
):
    batch = 10 if new < 500 else 100
    monkeypatch.setattr(settings, "health_poll_batch_size", batch)
    await two_pollers_and_new_devices(world.inventory, world.sf, new, batch=batch)


@pytest.mark.parametrize("new", [1, 200])
async def test_a_device_booked_before_the_next_registry_read_is_polled_in_the_next_tick(world, new):
    await one_poller_and_a_booking(world.inventory, world.sf, new, batch=10)


async def test_two_pollers_at_once_poll_each_new_device_once_and_lose_no_row(world, monkeypatch):
    """Ten rounds of twelve new devices, whose rows the newer poller's registry lists and
    the older one's does not, beside devices with no interval and deleted ones. The two
    tick at once; a row one of them had in hand when the other came by is left to the
    calm tick that follows, at the same time on the clock. After it every new device was
    polled exactly once in the round, so none was put off."""
    monkeypatch.setattr(settings, "health_poll_batch_size", 50)
    # Each question lets the other poller run.
    world.inventory.before_answer = lambda _asked: asyncio.sleep(0)
    older, newer = world.poller(), world.poller()
    await older.tick()
    polled: list[uuid.UUID] = []
    without: list[uuid.UUID] = []
    for _ in range(10):
        Clock.current += timedelta(seconds=20)
        new = await world.add([Clock.current] * 12, interval=DAY_SECONDS)
        without += await world.add([Clock.current] * 3, interval=None)
        for device_id in await world.add([Clock.current] * 3, interval=None):
            del world.inventory.intervals[device_id]
        newer.module._registry.update(dict.fromkeys(new, DAY_SECONDS))
        newer.module._registry_last_refresh = Clock.current
        assert not set(new) & set(older.registry)

        await asyncio.gather(older.tick(), newer.tick())
        await older.tick()

        polled += new
        assert sorted(d for d, _, _ in world.starts) == sorted(polled)
        rows = await world.rows()
        assert set(rows) == set(world.inventory.intervals)
        tomorrow = Clock.current + timedelta(days=1)
        assert {rows[d][2] for d in new} == {tomorrow}
        assert all(rows[d][3] is None for d in without)


@pytest.mark.parametrize("in_use_interval", [0, 45], ids=["keeps_the_time", "moves_the_poll"])
async def test_a_due_time_given_back_behind_a_booking_leaves_the_row_due(
    world, monkeypatch, in_use_interval
):
    """The booking's update of the row is not committed when the tick gives the due time
    back: Postgres evaluates the guard again on the committed row, whose next poll is
    the time the tick put there, or one in-use interval from now."""
    monkeypatch.setattr(settings, "health_poll_in_use_interval_seconds", in_use_interval)
    poller = world.poller(world.ticker_name)
    await poller.tick()
    Clock.current += timedelta(seconds=30)
    (device,) = await world.add([Clock.current], interval=DAY_SECONDS)
    pulled = Clock.current + (timedelta(seconds=in_use_interval) if in_use_interval else REFRESH)
    async with world.sf() as booking:

        async def _book(_asked):
            await booking.execute(
                update(DeviceHealthStatus)
                .where(DeviceHealthStatus.device_id == device)
                .values(poll_tier=TIER_IN_USE, next_poll_at=pulled)
            )

        world.inventory.before_answer = _book
        task = asyncio.create_task(poller.tick())
        await _seen_waiting(world, task)
        assert world.starts == []
        await booking.commit()
        await asyncio.wait_for(task, WAIT_SECONDS)

    assert [(d, at) for d, at, _ in world.starts] == [(device, Clock.current)]
    _, tier, next_poll_at, last_polled_at = (await world.rows())[device]
    interval = timedelta(seconds=in_use_interval or DAY_SECONDS)
    assert (tier, next_poll_at) == (TIER_IN_USE, Clock.current + interval)
    assert last_polled_at == Clock.current


async def test_a_tick_that_gives_due_times_back_never_deadlocks_with_a_booking(world):
    """A booking updates several rows in one transaction, in an order of its own. Here it
    holds the row the tick gives back last and, once the tick waits for it, updates the
    one the tick gave back first. The tick holds no lock on that one any more, so the
    booking goes on; a tick that kept both in one transaction would be the other half of
    a deadlock."""
    poller = world.poller(world.ticker_name)
    await poller.tick()
    Clock.current += timedelta(seconds=30)
    due = [Clock.current - timedelta(seconds=n) for n in (3, 2, 1)]
    ids = await world.add(due, interval=DAY_SECONDS)

    def _book(device_id):
        return (
            update(DeviceHealthStatus)
            .where(DeviceHealthStatus.device_id == device_id)
            .values(poll_tier=TIER_IN_USE)
        )

    async with world.sf() as booking:

        async def _hold_the_last(_asked):
            await booking.execute(_book(ids[-1]))

        world.inventory.before_answer = _hold_the_last
        task = asyncio.create_task(poller.tick())
        await _seen_waiting(world, task)
        await booking.execute(_book(ids[0]))
        await booking.commit()
        await asyncio.wait_for(task, WAIT_SECONDS)

    assert [d for d, _, _ in world.starts] == ids
    rows = await world.rows()
    assert [rows[d][1] for d in ids] == [TIER_IN_USE, TIER_IDLE, TIER_IN_USE]


async def test_no_row_lock_is_held_while_inventory_is_asked(world):
    """The answer can take seconds, and a booking of those devices must not wait for it."""
    poller = world.poller()
    await poller.tick()
    Clock.current += timedelta(seconds=30)
    ids = await world.add([Clock.current] * 5, interval=DAY_SECONDS)
    seen = []

    async def _rows_are_free(asked):
        async with world.sf() as s:
            free = await s.execute(
                select(DeviceHealthStatus.device_id, DeviceHealthStatus.next_poll_at)
                .where(DeviceHealthStatus.device_id.in_(asked))
                .with_for_update(nowait=True)
            )
            seen.extend(free.all())

    world.inventory.before_answer = _rows_are_free
    await poller.tick()
    assert sorted(seen) == sorted((d, Clock.current + REFRESH) for d in ids)
    assert sorted(d for d, _, _ in world.starts) == sorted(ids)
    assert {row[1] for d, row in (await world.rows()).items() if d in ids} == {TIER_IDLE}
