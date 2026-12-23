"""Postgres-live proof that the removal of a deleted device's health row holds under
concurrent writers (issue #2134, OPS-POLL-15, OPS-POLL-16), and that a tick's two
shares, polls and rows outside the registry, hold under them too (issue #2189,
OPS-POLL-4).

Invariant: whatever writer meets the removal, a row of a deleted device is gone after a
later tick, a row of a device that exists is never removed, and no writer raises. The
SQLite tests (tests/test_health_row_removal.py) pin the predicate, but one SQLite
connection cannot make two writers contend for a row. Here each writer is a real asyncio
task on its own Postgres connection, and a third connection holds the row lock until
each writer under test is seen waiting on it in pg_stat_activity, by the application
name of its own engine:

  - a removal that waits behind a booking's uncommitted tier update removes the row when
    that update left the claim in place, and leaves it when the update pulled the next
    poll earlier; the next tick then removes it;
  - `apply_tier_transition` waiting behind an uncommitted removal inserts a new row, due
    at once, which the next tick removes;
  - a poll that ends while a peer's removal is uncommitted waits for it and writes
    nothing, instead of bringing the row back or failing on a row that is gone;
  - two ticks at once over the same rows, some registered and some not, remove each row
    of a deleted device exactly once, and keep every row of a device that exists;
  - removals of several devices against tier updates of the same devices in the opposite
    order never deadlock;
  - the refresh statement that makes far-off rows due never waits for a booking's row
    lock: it passes over the locked row, takes the others, and takes that row at the next
    refresh, and a row a booking pulled closer meanwhile keeps the booking's schedule;
  - a tick never waits for a booking's row locks: it passes over the locked rows of both
    kinds, fills each share with the next ones, and takes the others at a later tick, and
    it holds no lock on the rows it asks inventory about;
  - two ticks at once ask about different rows outside the registry, a full share each;
  - a tick takes no row that a peer's tick took between its read and its locks;
  - two ticks, the refresh statement, and a booking at once over the same devices
    raise nothing, lose no row of a device that exists, and poll no device twice.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema
of its own, created and committed for the test and dropped after, whose tables are built
from the models and which already holds other devices' rows, asserted unchanged. The
gate's own scheduler ticks over the execution schema, so rows seeded there could be
removed by it in the middle of a test; the suite writes nothing to that schema (its only
statements there are the scratch schemas' CREATE and DROP and the schema check).
Inventory and the driver are patched.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from app.config import settings
from app.database import Base
from app.models.device_health_status import DeviceHealthStatus
from app.models.outbox import OutboxEvent
from app.services import health_scheduler
from app.services.device_absence import DevicesAnswer
from app.services.health_scheduler import (
    CLAIM_WINDOW,
    TIER_IDLE,
    TIER_IN_USE,
    _make_unregistered_rows_due,
    _remove_rows_of_absent_devices,
    apply_tier_transition,
    fire_poll,
    run_tick,
)
from fastapi import HTTPException
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


EXECUTION_SCHEMA = "execution"
WAIT_SECONDS = 5.0
# Not CLAIM_WINDOW, which equals the default period: a removal guarded on the wrong one
# of the two must fail here.
REFRESH = timedelta(seconds=120)


def _engine(schema: str, application_name: str = "herd_health_row"):
    return create_async_engine(
        PG_DSN,
        connect_args={
            "server_settings": {
                "search_path": schema,
                "lock_timeout": "5s",
                "application_name": application_name,
            }
        },
    )


class _Ledger:
    """A scratch schema holding other devices' health rows, and the patched inventory."""

    def __init__(self, engine, schema_name: str):
        self.engine = engine
        self.schema_name = schema_name
        self.sf = async_sessionmaker(engine, expire_on_commit=False)
        self.existing: set[uuid.UUID] = set()
        self.foreign: dict[uuid.UUID, tuple] = {}
        self.asked: list[list[uuid.UUID]] = []
        self.polled: list[uuid.UUID] = []

    async def add(self, *, next_poll_at: datetime, tier: str = TIER_IDLE, **values) -> uuid.UUID:
        device_id = uuid.uuid4()
        async with self.sf() as s:
            s.add(
                DeviceHealthStatus(
                    device_id=device_id, next_poll_at=next_poll_at, poll_tier=tier, **values
                )
            )
            await s.commit()
        return device_id

    async def rows(self) -> dict[uuid.UUID, tuple]:
        async with self.sf() as s:
            found = (await s.execute(select(DeviceHealthStatus))).scalars().all()
        return {
            r.device_id: (
                r.last_status,
                r.poll_tier,
                r.next_poll_at,
                r.consecutive_failures,
                r.last_polled_at,
                r.updated_at,
            )
            for r in found
        }

    async def seed_foreign(self) -> None:
        """Other devices' rows in every tier and status, none due."""
        now = datetime.now(timezone.utc)
        for n, status in enumerate(("UNKNOWN", "HEALTHY", "DEGRADED", "UNREACHABLE")):
            await self.add(
                next_poll_at=now + timedelta(hours=n + 1),
                tier=(TIER_IDLE, TIER_IN_USE)[n % 2],
                last_status=status,
                consecutive_failures=n,
            )
        self.foreign = await self.rows()

    async def own(self) -> dict[uuid.UUID, tuple]:
        return {d: row for d, row in (await self.rows()).items() if d not in self.foreign}

    async def tick(self, sf=None) -> None:
        await run_tick(sf or self.sf, client=None)

    async def make_due(self, *device_ids) -> None:
        async with self.sf() as s:
            await s.execute(
                update(DeviceHealthStatus)
                .where(DeviceHealthStatus.device_id.in_(device_ids))
                .values(next_poll_at=datetime.now(timezone.utc) - timedelta(seconds=1))
            )
            await s.commit()


@pytest.fixture
async def ledger(monkeypatch):
    name = f"health_row_{uuid.uuid4().hex[:12]}"
    execution = _engine(EXECUTION_SCHEMA)
    await assert_connected_schema(execution, EXECUTION_SCHEMA)
    async with execution.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{name}"'))
    engine = _engine(name)
    try:
        await assert_connected_schema(engine, name)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        ledger = _Ledger(engine, name)
        await ledger.seed_foreign()

        async def _ask(device_ids):
            """No device outside the registry has an interval: that is
            test_health_first_poll_live_pg.py's."""
            ledger.asked.append(list(device_ids))
            await asyncio.sleep(0)
            return DevicesAnswer(
                absent={d for d in device_ids if d not in ledger.existing},
                intervals={d: None for d in device_ids if d in ledger.existing},
            )

        async def _absent(device_ids):
            return (await _ask(device_ids)).absent

        async def _fetch_device(device_id):
            ledger.polled.append(device_id)
            if device_id not in ledger.existing:
                raise HTTPException(status_code=404, detail=f"Device {device_id} not found")
            raise HTTPException(status_code=503, detail="Failed to fetch device: stubbed")

        monkeypatch.setattr(health_scheduler, "ask_inventory_about", _ask)
        monkeypatch.setattr(health_scheduler, "devices_absent_from_inventory", _absent)
        monkeypatch.setattr(health_scheduler, "fetch_device", _fetch_device)
        monkeypatch.setattr(health_scheduler, "_refresh_registry_if_due", AsyncMock())
        # The registry the tests fill was read: before that a tick takes no row outside it.
        monkeypatch.setattr(health_scheduler, "_registry_last_refresh", datetime.now(timezone.utc))
        assert REFRESH != CLAIM_WINDOW
        monkeypatch.setattr(
            settings, "health_poll_registry_refresh_seconds", int(REFRESH.total_seconds())
        )
        monkeypatch.setattr(settings, "health_poll_in_use_interval_seconds", 0)
        monkeypatch.setattr(settings, "health_poll_batch_size", 50)
        monkeypatch.setattr(settings, "health_poll_max_concurrency", 4)
        health_scheduler._registry.clear()
        yield ledger
        rows = await ledger.rows()
        assert {d: rows.get(d) for d in ledger.foreign} == ledger.foreign
    finally:
        health_scheduler._registry.clear()
        await engine.dispose()
        async with execution.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))
        await execution.dispose()


class _Writer:
    """A session factory on an engine of its own, so its lock wait has a name."""

    def __init__(self, ledger: _Ledger):
        self.name = f"herd_hr_{uuid.uuid4().hex[:12]}"
        self.engine = _engine(ledger.schema_name, self.name)
        self.sf = async_sessionmaker(self.engine, expire_on_commit=False)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.engine.dispose()


async def _seen_waiting(ledger: _Ledger, writer: _Writer, task: asyncio.Task) -> None:
    """Return once `writer` waits on a lock; fail when it ends or never waits."""
    deadline = asyncio.get_running_loop().time() + WAIT_SECONDS
    async with ledger.sf() as s:
        while asyncio.get_running_loop().time() < deadline:
            waiting = await s.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE application_name = :name AND wait_event_type = 'Lock'"
                ),
                {"name": writer.name},
            )
            if waiting:
                return
            assert not task.done(), "the writer ended without waiting on the row lock"
            await s.rollback()
            await asyncio.sleep(0.02)
    pytest.fail("the writer never waited on the row lock")


def _update_row(device_id, **values):
    return (
        update(DeviceHealthStatus)
        .where(DeviceHealthStatus.device_id == device_id)
        .values(**values)
        .execution_options(synchronize_session=False)
    )


async def test_a_removal_behind_a_tier_update_that_keeps_the_claim_removes_the_row(ledger):
    claim = datetime.now(timezone.utc) + CLAIM_WINDOW
    device_id = await ledger.add(next_poll_at=claim)
    async with _Writer(ledger) as remover, ledger.sf() as booking:
        await booking.execute(_update_row(device_id, poll_tier=TIER_IN_USE))
        task = asyncio.create_task(_remove_rows_of_absent_devices(remover.sf, [device_id], claim))
        await _seen_waiting(ledger, remover, task)
        await booking.commit()
        await task
    assert await ledger.own() == {}


async def test_a_removal_behind_a_tier_update_that_moves_the_poll_leaves_the_row(ledger):
    """The booking pulled the poll earlier while the removal waited: Postgres evaluates
    the guard again on the committed row and it no longer holds. The row is due under its
    new schedule, and that tick removes it."""
    claim = datetime.now(timezone.utc) + CLAIM_WINDOW
    device_id = await ledger.add(next_poll_at=claim)
    pulled = datetime.now(timezone.utc) - timedelta(seconds=1)
    async with _Writer(ledger) as remover, ledger.sf() as booking:
        await booking.execute(_update_row(device_id, poll_tier=TIER_IN_USE, next_poll_at=pulled))
        task = asyncio.create_task(_remove_rows_of_absent_devices(remover.sf, [device_id], claim))
        await _seen_waiting(ledger, remover, task)
        await booking.commit()
        await task
    ((_, tier, next_poll_at, *_rest),) = (await ledger.own()).values()
    assert (tier, next_poll_at) == (TIER_IN_USE, pulled)
    await ledger.tick()
    assert await ledger.own() == {}


async def test_a_booking_behind_an_uncommitted_removal_leaves_a_row_the_next_tick_removes(ledger):
    device_id = await ledger.add(next_poll_at=datetime.now(timezone.utc) + CLAIM_WINDOW)
    async with _Writer(ledger) as booking, ledger.sf() as removal:
        await removal.execute(
            delete(DeviceHealthStatus)
            .where(DeviceHealthStatus.device_id == device_id)
            .execution_options(synchronize_session=False)
        )
        task = asyncio.create_task(apply_tier_transition(booking.sf, [str(device_id)], TIER_IN_USE))
        await _seen_waiting(ledger, booking, task)
        await removal.commit()
        await task
    ((_, tier, next_poll_at, *_rest),) = (await ledger.own()).values()
    assert tier == TIER_IN_USE
    assert next_poll_at <= datetime.now(timezone.utc)
    await ledger.tick()
    assert await ledger.own() == {}


async def test_a_poll_that_ends_behind_an_uncommitted_removal_writes_nothing(ledger, monkeypatch):
    """The poll outlived its claim window and a peer is removing the row. Without the
    row lock on its read the poll finds the row, then fails on its update; writing the
    row again would bring the deleted device back."""
    device_id = await ledger.add(next_poll_at=datetime.now(timezone.utc) + CLAIM_WINDOW)
    ledger.existing.add(device_id)  # as the slow poll read it, before the delete
    monkeypatch.setattr(settings, "health_poll_max_consecutive_failures", 1)
    async with _Writer(ledger) as poller, ledger.sf() as removal:
        await removal.execute(
            delete(DeviceHealthStatus)
            .where(DeviceHealthStatus.device_id == device_id)
            .execution_options(synchronize_session=False)
        )
        task = asyncio.create_task(fire_poll(poller.sf, device_id, 60))
        await _seen_waiting(ledger, poller, task)
        await removal.commit()
        await task
    assert await ledger.own() == {}
    async with ledger.sf() as s:
        assert (await s.execute(select(OutboxEvent))).scalars().all() == []


async def test_two_ticks_at_once_remove_each_deleted_devices_row_once(ledger, caplog):
    """Five rounds of two replicas over eight due rows: four of deleted devices and four
    of devices that exist, half of each still in the registry."""
    kept: set[uuid.UUID] = set()
    async with _Writer(ledger) as one, _Writer(ledger) as two:
        for _ in range(5):
            due = datetime.now(timezone.utc) - timedelta(seconds=1)
            gone = [await ledger.add(next_poll_at=due) for _ in range(4)]
            live = [await ledger.add(next_poll_at=due) for _ in range(4)]
            ledger.existing.update(live)
            kept.update(live)
            for device_id in (*gone[:2], *live[:2]):
                health_scheduler._registry[device_id] = 60
            caplog.clear()
            with caplog.at_level(logging.INFO):
                await asyncio.gather(ledger.tick(one.sf), ledger.tick(two.sf))
            assert set(await ledger.own()) == kept
            removed = [
                r.device_id
                for r in caplog.records
                if getattr(r, "action", None) == "health_row_removed"
            ]
            assert sorted(removed) == sorted(str(d) for d in gone)
            assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_removals_and_bookings_of_the_same_devices_never_deadlock(ledger):
    """Twenty rounds: a booking updates eight rows in one statement while a removal takes
    the same devices in the opposite order. Neither raises, and once the rounds are over
    one tick clears what the bookings put back."""
    async with _Writer(ledger) as remover, _Writer(ledger) as booking:
        for _ in range(20):
            claim = datetime.now(timezone.utc) + CLAIM_WINDOW
            ids = [await ledger.add(next_poll_at=claim) for _ in range(8)]
            await asyncio.gather(
                _remove_rows_of_absent_devices(remover.sf, ids[::-1], claim),
                apply_tier_transition(booking.sf, [str(d) for d in ids], TIER_IN_USE),
            )
        left = await ledger.own()
        await ledger.make_due(*left)
        while await ledger.own():
            before = len(await ledger.own())
            await ledger.tick()
            assert len(await ledger.own()) < before


async def test_a_refresh_never_waits_for_a_bookings_row_lock(ledger):
    """A booking has updated one far-off row and not committed, and will update a second
    one after the refresh, as one multi-row tier update does. The refresh finishes while
    the first lock is held, so the two can never wait for each other: it leaves the
    locked row, makes the other due, and takes the locked one at the next refresh."""
    now = datetime.now(timezone.utc)
    day = now + timedelta(days=1)
    locked, free = await ledger.add(next_poll_at=day), await ledger.add(next_poll_at=day)
    async with _Writer(ledger) as refresher, ledger.sf() as booking:
        await booking.execute(_update_row(locked, poll_tier=TIER_IN_USE))
        async with refresher.sf() as s:
            await asyncio.wait_for(
                _make_unregistered_rows_due(s, ledger.foreign.keys(), now), WAIT_SECONDS / 2
            )
        await booking.execute(_update_row(free, poll_tier=TIER_IN_USE))
        await booking.commit()
        rows = await ledger.own()
        assert [rows[d][1:3] for d in (locked, free)] == [(TIER_IN_USE, day), (TIER_IN_USE, now)]
        async with refresher.sf() as s:
            await _make_unregistered_rows_due(s, ledger.foreign.keys(), now)
    assert (await ledger.own())[locked][1:3] == (TIER_IN_USE, now)
    await ledger.tick()
    assert await ledger.own() == {}


async def test_a_row_a_booking_pulled_closer_during_the_refresh_keeps_that_schedule(ledger):
    """The booking commits between the refresh's read of the far-off rows and its lock
    on them: the row is no longer over one refresh ahead, so it is not taken."""
    now = datetime.now(timezone.utc)
    pulled = now + timedelta(seconds=60)
    device_id = await ledger.add(next_poll_at=now + timedelta(days=1))
    async with ledger.sf() as refresh:
        real_execute, statements = refresh.execute, []

        async def _booking_after_the_first_read(statement, *args, **kwargs):
            result = await real_execute(statement, *args, **kwargs)
            statements.append(statement)
            if len(statements) == 1:
                async with ledger.sf() as booking:
                    await booking.execute(_update_row(device_id, next_poll_at=pulled))
                    await booking.commit()
            return result

        refresh.execute = _booking_after_the_first_read
        await _make_unregistered_rows_due(refresh, ledger.foreign.keys(), now)
    assert len(statements) == 3
    assert (await ledger.own())[device_id][2] == pulled


async def _due_devices(ledger: _Ledger, count: int, *, registered: bool) -> list[uuid.UUID]:
    """`count` due rows of devices that exist, one second apart, returned oldest first.

    Inserted newest first, so a read that names no order does not give the due order.
    """
    now = datetime.now(timezone.utc)
    due = [now - timedelta(seconds=60 - n) for n in range(count)]
    ids = [await ledger.add(next_poll_at=at) for at in reversed(due)][::-1]
    ledger.existing.update(ids)
    if registered:
        health_scheduler._registry.update(dict.fromkeys(ids, 60))
    return ids


async def test_a_tick_passes_over_a_bookings_locked_rows_and_fills_both_shares(ledger, monkeypatch):
    """The booking holds the oldest rows of each kind, more than one locking statement
    names. The tick finishes while those locks are held, with a full share of the next
    rows of each kind; the locked rows keep their schedule and go in the ticks after.
    Inventory is asked once the tick's own locks are gone: its answer can take seconds,
    and a booking of those devices must not wait for it."""
    answer = health_scheduler.ask_inventory_about

    async def _answer_with_the_rows_free(device_ids):
        async with ledger.sf() as s:
            await s.execute(
                select(DeviceHealthStatus.device_id)
                .where(DeviceHealthStatus.device_id.in_(device_ids))
                .with_for_update(nowait=True)
            )
        return await answer(device_ids)

    monkeypatch.setattr(health_scheduler, "ask_inventory_about", _answer_with_the_rows_free)
    monkeypatch.setattr(settings, "health_poll_batch_size", 2)
    monkeypatch.setattr(health_scheduler, "UNREGISTERED_ROWS_PER_TICK", 2)
    monkeypatch.setattr(health_scheduler, "DUE_ROWS_CHUNK", 2)
    registered = await _due_devices(ledger, 6, registered=True)
    outside = await _due_devices(ledger, 6, registered=False)
    held = [*registered[:3], *outside[:3]]
    before = await ledger.own()
    async with ledger.sf() as booking:
        await booking.execute(
            update(DeviceHealthStatus)
            .where(DeviceHealthStatus.device_id.in_(held))
            .values(poll_tier=TIER_IN_USE)
            .execution_options(synchronize_session=False)
        )
        async with _Writer(ledger) as ticker:
            await asyncio.wait_for(ledger.tick(ticker.sf), WAIT_SECONDS / 2)
        assert sorted(ledger.polled) == sorted(registered[3:5])
        assert [sorted(ids) for ids in ledger.asked] == [sorted(outside[3:5])]
        await booking.commit()
    after = await ledger.own()
    assert {d: after[d][1:3] for d in held} == {d: (TIER_IN_USE, before[d][2]) for d in held}

    await ledger.tick()
    await ledger.tick()
    assert sorted(ledger.polled) == sorted(registered)
    assert sorted(d for ids in ledger.asked for d in ids) == sorted(outside)
    now = datetime.now(timezone.utc)
    rows = await ledger.own()
    assert set(rows) == ledger.existing
    assert all(row[2] > now for row in rows.values())


async def test_two_ticks_at_once_ask_about_different_rows_a_full_share_each(ledger, monkeypatch):
    """Ten rounds, twice a share of rows outside the registry beside due polls: every
    row is asked about once, by one tick or the other, and no poll starts twice."""
    monkeypatch.setattr(health_scheduler, "UNREGISTERED_ROWS_PER_TICK", 4)
    monkeypatch.setattr(health_scheduler, "DUE_ROWS_CHUNK", 3)
    registered = await _due_devices(ledger, 6, registered=True)
    outside = await _due_devices(ledger, 8, registered=False)
    async with _Writer(ledger) as one, _Writer(ledger) as two:
        for _ in range(10):
            ledger.asked.clear()
            ledger.polled.clear()
            await ledger.make_due(*registered, *outside)
            await asyncio.gather(ledger.tick(one.sf), ledger.tick(two.sf))
            assert [len(ids) for ids in ledger.asked] == [4, 4]
            assert sorted(d for ids in ledger.asked for d in ids) == sorted(outside)
            assert sorted(ledger.polled) == sorted(registered)


async def test_a_tick_leaves_the_rows_a_peer_took_after_its_read(ledger, monkeypatch):
    """A peer's whole tick runs between this tick's read of the due ids and its locks.
    The rows are no longer due when they are locked, so neither kind is taken again: no
    second question, no second poll, and the peer's schedule stands."""
    registered = await _due_devices(ledger, 3, registered=True)
    outside = await _due_devices(ledger, 3, registered=False)
    real_due_ids, after_peer = health_scheduler._due_ids, {}

    async def _read_then_peer_tick(db, now):
        due = await real_due_ids(db, now)
        monkeypatch.setattr(health_scheduler, "_due_ids", real_due_ids)
        async with _Writer(ledger) as peer:
            await ledger.tick(peer.sf)
        after_peer.update(await ledger.own())
        assert set(due) == set(after_peer)
        return due

    monkeypatch.setattr(health_scheduler, "_due_ids", _read_then_peer_tick)
    await ledger.tick()

    assert [sorted(ids) for ids in ledger.asked] == [sorted(outside)]
    assert sorted(ledger.polled) == sorted(registered)
    assert await ledger.own() == after_peer


async def test_ticks_refreshes_and_bookings_at_once_lose_no_row_and_poll_no_device_twice(
    ledger, caplog
):
    """Twenty rounds over 24 due rows of each kind, a third of them of deleted devices,
    and 8 far-off rows for the refresh statement: two ticks, two refreshes, and a booking
    of every device followed by its end, all at once. A row the bookings held is left to the
    calm tick that follows, after which every device that exists has its row, every
    registered one was polled exactly once in the round, and no deleted device has one."""
    registered = await _due_devices(ledger, 16, registered=True)
    outside = await _due_devices(ledger, 24, registered=False)
    kept = {*registered, *outside}
    async with (
        _Writer(ledger) as one,
        _Writer(ledger) as two,
        _Writer(ledger) as booking,
        _Writer(ledger) as refresher,
    ):

        async def _refresh():
            async with refresher.sf() as s:
                await _make_unregistered_rows_due(
                    s, {*health_scheduler._registry, *ledger.foreign}, datetime.now(timezone.utc)
                )

        async def _book_and_release(device_ids):
            await apply_tier_transition(booking.sf, device_ids, TIER_IN_USE)
            await apply_tier_transition(booking.sf, device_ids, TIER_IDLE)

        for _ in range(20):
            now = datetime.now(timezone.utc)
            gone = [await ledger.add(next_poll_at=now) for _ in range(16)]
            health_scheduler._registry.update(dict.fromkeys(gone[:8], 60))
            await ledger.make_due(*registered, *outside[:16])
            async with ledger.sf() as s:
                await s.execute(
                    update(DeviceHealthStatus)
                    .where(DeviceHealthStatus.device_id.in_(outside[16:]))
                    .values(next_poll_at=now + timedelta(days=1))
                )
                await s.commit()
            ledger.polled.clear()
            everything = [str(d) for d in (*registered, *outside, *gone)]
            caplog.clear()
            with caplog.at_level(logging.INFO):
                await asyncio.gather(
                    ledger.tick(one.sf),
                    ledger.tick(two.sf),
                    _refresh(),
                    _refresh(),
                    _book_and_release(everything),
                )
                # What a booking put back for a deleted device, or held, is still due.
                await ledger.tick()
            assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
            assert set(await ledger.own()) == kept
            assert sorted(d for d in ledger.polled if d in kept) == sorted(registered)
            for device_id in gone[:8]:
                del health_scheduler._registry[device_id]
