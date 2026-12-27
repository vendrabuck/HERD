"""A device's first health poll does not wait for a registry read (issue #2216,
OPS-POLL-2, OPS-POLL-4, OPS-POLL-13, OPS-POLL-14).

A poller whose registry is older than a device's poll interval meets the device's due
row as one outside its registry. Inventory's answer about the row names the interval, so
the device joins the registry and its row is due as before, in the same tick. Every test
runs the real tick, on a clock the test moves, with inventory answered at the HTTP level
(`_health_pollers`); another device's row, registered and not due, comes out as it went
in. The same cases on Postgres, and the writers that meet a tick, are in
tests/test_health_first_poll_live_pg.py.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.config import settings
from app.database import Base
from app.models.device_health_status import DeviceHealthStatus
from app.services.health_scheduler import CLAIM_WINDOW, TIER_IDLE, TIER_IN_USE
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.sql.dml import Update

from tests._driver_audit import record_extras
from tests._health_pollers import (
    DAY_SECONDS,
    START,
    TOKEN,
    Clock,
    FakeInventory,
    Poller,
    Timeline,
    one_poller_and_a_booking,
    two_pollers_and_new_devices,
)

pytestmark = pytest.mark.asyncio

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

REFRESH = timedelta(seconds=300)
OTHER_DEVICE = uuid.uuid4()
OTHER_NEXT_POLL = START + timedelta(seconds=DAY_SECONDS)
MARKER = "UPSTREAM-BODY-TEXT"


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


async def _add_rows(times: list[datetime], **values) -> list[uuid.UUID]:
    ids = [uuid.uuid4() for _ in times]
    async with TestSessionLocal() as db:
        db.add_all(
            DeviceHealthStatus(device_id=d, next_poll_at=at, **values)
            for d, at in zip(ids, times, strict=True)
        )
        await db.commit()
    return ids


async def _next_polls() -> dict[uuid.UUID, datetime]:
    async with TestSessionLocal() as db:
        rows = (await db.execute(select(DeviceHealthStatus))).scalars().all()
    return {row.device_id: _as_utc(row.next_poll_at) for row in rows}


@pytest.fixture
async def inventory(monkeypatch):
    fake = FakeInventory()
    fake.intervals[OTHER_DEVICE] = DAY_SECONDS
    fake.patch(monkeypatch)
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    monkeypatch.setattr(settings, "health_poll_registry_refresh_seconds", REFRESH.seconds)
    monkeypatch.setattr(settings, "health_poll_batch_size", 10)
    monkeypatch.setattr(settings, "health_poll_max_concurrency", 1)
    monkeypatch.setattr(settings, "health_poll_in_use_interval_seconds", 0)
    monkeypatch.setattr(settings, "health_poll_idle_interval_seconds", 0)
    Clock.current = START
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with TestSessionLocal() as db:
        db.add(
            DeviceHealthStatus(
                device_id=OTHER_DEVICE, next_poll_at=OTHER_NEXT_POLL, last_polled_at=START
            )
        )
        await db.commit()
    yield fake
    assert (await _next_polls())[OTHER_DEVICE] == OTHER_NEXT_POLL
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def poller(inventory):
    """A poller that has just read a registry listing only the other device."""
    starts: list = []
    poller = Poller(TestSessionLocal, starts)
    poller.starts = starts
    await poller.tick()
    assert poller.registry == {OTHER_DEVICE: DAY_SECONDS}
    Clock.current += timedelta(seconds=30)
    return poller


# --- The issue's cases: every first poll within the stated number of ticks ---


@pytest.mark.parametrize("new", [3, 25, 700], ids=["below_batch", "above_batch", "above_500"])
async def test_a_second_poller_with_an_older_registry_makes_no_first_poll_late(
    inventory, monkeypatch, new
):
    batch = 10 if new < 500 else 100
    monkeypatch.setattr(settings, "health_poll_batch_size", batch)
    await two_pollers_and_new_devices(inventory, TestSessionLocal, new, batch=batch)


@pytest.mark.parametrize("new", [1, 25, 700])
async def test_a_device_booked_before_the_next_registry_read_is_polled_in_the_next_tick(
    inventory, monkeypatch, new
):
    batch = 10 if new < 500 else 100
    monkeypatch.setattr(settings, "health_poll_batch_size", batch)
    await one_poller_and_a_booking(inventory, TestSessionLocal, new, batch=batch)


async def test_a_row_put_off_before_the_device_got_its_interval_is_put_off_no_further(inventory):
    """A booked device with no interval: its row is put off at 0 s, as it should be. The
    interval comes at 310 s, after the read at 300 s, and the row comes due at 330 s with
    a registry that does not list it."""
    starts: list = []
    poller = Poller(TestSessionLocal, starts)
    (device,) = await _add_rows([START + timedelta(seconds=30)])
    inventory.intervals[device] = None
    timeline = Timeline()
    timeline.every(30, poller.tick, first=0, until=600)
    timeline.at(310, lambda: inventory.intervals.update({device: DAY_SECONDS}))
    await timeline.run()
    assert [(d, at) for d, at, _ in starts] == [(device, START + timedelta(seconds=330))]


async def test_an_older_registry_puts_off_no_later_poll_either(inventory):
    """The issue's last case: an interval shorter than the refresh period, two pollers.
    From one poll to the next is never more than the interval and one tick."""
    starts: list = []
    old, newer = Poller(TestSessionLocal, starts), Poller(TestSessionLocal, starts)
    device = uuid.uuid4()
    timeline = Timeline()
    timeline.every(30, old.tick, first=0, until=600)
    timeline.at(15, lambda: inventory.intervals.update({device: 45}))
    timeline.every(30, newer.tick, first=20, until=600)
    await timeline.run()
    times = [at for _, at, _ in starts]
    assert times[0] == START + timedelta(seconds=20)
    gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
    assert max(gaps) <= timedelta(seconds=45 + 30)
    assert times[-1] >= START + timedelta(seconds=600 - 75)


@pytest.mark.parametrize("pollers", [1, 2])
@pytest.mark.parametrize("devices", [3, 700])
async def test_a_device_with_no_interval_is_asked_about_at_most_once_a_refresh(
    inventory, devices, pollers
):
    """The other half: an answer that says "no interval" puts the row off, whichever
    poller asked, and polls nothing."""
    starts: list = []
    ids = await _add_rows([START] * devices)
    inventory.intervals.update(dict.fromkeys(ids))
    timeline = Timeline()
    for n in range(pollers):
        timeline.every(30, Poller(TestSessionLocal, starts).tick, first=15 * n, until=900)
    await timeline.run()
    asked_at: dict[uuid.UUID, list[datetime]] = {d: [] for d in ids}
    for at, asked in inventory.asked:
        for device_id in asked:
            asked_at[device_id].append(at)
    for times in asked_at.values():
        assert len(times) >= 3
        assert all(b - a >= REFRESH for a, b in zip(times, times[1:], strict=False))
    assert starts == []
    assert set(await _next_polls()) == {OTHER_DEVICE, *ids}


# --- What each answer about a row outside the registry does ---


@pytest.mark.parametrize("interval", [30, 60, 2147483647])
async def test_a_usable_interval_registers_the_device_and_polls_it_in_the_same_tick(
    inventory, poller, interval
):
    """The registry then holds what the next registry read gives for the device, and
    one request did both."""
    (device,) = await _add_rows([Clock.current])
    inventory.intervals[device] = interval

    stats = await poller.tick()

    assert [(d, at) for d, at, _ in poller.starts] == [(device, Clock.current)]
    assert stats == {
        "rows_due": 1,
        "rows_unregistered": 0,
        "rows_claimed": 1,
        "polls_fired": 1,
        "polls_deferred": 0,
    }
    assert (await _next_polls())[device] == Clock.current + timedelta(seconds=interval)
    assert (len(inventory.asked), inventory.registry_reads) == (1, 1)
    learned = poller.registry
    Clock.current = START + REFRESH
    await poller.tick()
    assert inventory.registry_reads == 2
    assert poller.registry == learned == {OTHER_DEVICE: DAY_SECONDS, device: interval}


# Values the entry's field can hold that no registry read would keep (OPS-POLL-2), and
# whether the poller counts them as skipped. Null is an answer, not a bad value.
NOT_REGISTERED = {
    "null": (None, False),
    "below_floor": (29, True),
    "zero": (0, True),
    "negative": (-60, True),
    "true": (True, True),
    "false": (False, True),
    "fraction": (60.5, True),
    "whole_fraction": (60.0, True),
    "string": ("60", True),
    "text": (MARKER, True),
    "empty_string": ("", True),
    "list": ([60], True),
    "empty_list": ([], True),
    "object": ({"seconds": 60}, True),
}


@pytest.mark.parametrize("case", NOT_REGISTERED)
async def test_an_interval_a_registry_read_would_not_keep_puts_the_row_off(
    inventory, poller, caplog, case
):
    """Beside a device whose interval is usable and one that was deleted: neither the
    poll nor the removal minds the bad value, and one warning gives the number."""
    value, counted = NOT_REGISTERED[case]
    unusable, usable, gone = await _add_rows([Clock.current] * 3)
    inventory.intervals.update({unusable: value, usable: 60})

    with caplog.at_level(logging.INFO):
        stats = await poller.tick()

    assert [d for d, _, _ in poller.starts] == [usable]
    assert poller.registry == {OTHER_DEVICE: DAY_SECONDS, usable: 60}
    rows = await _next_polls()
    assert rows[unusable] == Clock.current + REFRESH
    assert gone not in rows
    assert (stats["rows_due"], stats["rows_unregistered"], stats["polls_fired"]) == (3, 2, 1)
    skipped = [r.getMessage() for r in caplog.records if "skipped" in r.getMessage()]
    message = (
        "health scheduler: skipped 1 of 2 devices asked about whose poll interval is not usable"
    )
    assert skipped == ([message] if counted else [])
    assert MARKER not in caplog.text


async def test_an_inventory_that_predates_the_field_changes_nothing(inventory, poller, caplog):
    """A rolling upgrade, this service first: the answer names no interval, so the row is
    put off as before and polled once it is due again, the registry read by then."""
    (device,) = await _add_rows([Clock.current])
    inventory.intervals[device] = DAY_SECONDS
    inventory.names_the_interval = False

    with caplog.at_level(logging.INFO):
        await poller.tick()
    assert (await _next_polls())[device] == Clock.current + REFRESH
    assert poller.starts == []
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    Clock.current += REFRESH
    await poller.tick()
    assert [d for d, _, _ in poller.starts] == [device]


# --- The registry afterwards ---


async def test_the_next_registry_read_wins_over_what_an_answer_named(inventory, poller):
    """The interval changes, or goes, between the answer and the next read."""
    changed, cleared = await _add_rows([Clock.current] * 2)
    inventory.intervals.update({changed: 60, cleared: 60})
    await poller.tick()
    assert poller.registry == {OTHER_DEVICE: DAY_SECONDS, changed: 60, cleared: 60}
    inventory.intervals.update({changed: 90, cleared: None})
    poller.starts.clear()

    Clock.current = START + REFRESH
    await poller.tick()

    assert poller.registry == {OTHER_DEVICE: DAY_SECONDS, changed: 90}
    assert [d for d, _, _ in poller.starts] == [changed]
    assert (await _next_polls())[cleared] == Clock.current + REFRESH


async def test_polls_go_on_while_the_registry_route_fails_and_the_batch_route_answers(
    inventory, poller
):
    """A device with a row is learned and polled at its interval; one with no row waits
    for a registry read that succeeds, which alone inserts rows."""
    inventory.registry_up = False
    (with_row,) = await _add_rows([Clock.current])
    without_row = uuid.uuid4()
    inventory.intervals.update({with_row: 60, without_row: 60})
    begin = Clock.current
    for n in range(24):
        Clock.current = begin + timedelta(seconds=30 * n)
        await poller.tick()
    assert [(d, at) for d, at, _ in poller.starts] == [
        (with_row, begin + timedelta(seconds=60 * n)) for n in range(12)
    ]
    assert without_row not in await _next_polls()
    assert len(inventory.asked) == 1

    inventory.registry_up = True
    Clock.current += timedelta(seconds=30)
    await poller.tick()
    assert without_row in [d for d, _, _ in poller.starts]


async def test_before_the_first_registry_read_no_row_is_asked_about(inventory):
    """An empty registry lacks the whole fleet, so the poller waits for its first read."""
    starts: list = []
    poller = Poller(TestSessionLocal, starts)
    inventory.registry_up = False
    (device,) = await _add_rows([START])
    inventory.intervals[device] = 60
    stats = await poller.tick()
    assert (stats["rows_due"], stats["rows_unregistered"], stats["polls_fired"]) == (1, 1, 0)
    assert (inventory.asked, starts, (await _next_polls())[device]) == ([], [], START)


# --- The row's place among the due rows ---


async def test_a_learned_row_keeps_its_place_among_the_due_rows(inventory, poller, monkeypatch):
    """Registered and learned rows take turns in due order, and those past the batch keep
    their due time, so no poll waits longer than the rows due before it need."""
    monkeypatch.setattr(settings, "health_poll_batch_size", 2)
    due = [Clock.current - timedelta(seconds=n) for n in range(6, 0, -1)]
    rows = await _add_rows(due)
    inventory.intervals.update(dict.fromkeys(rows, DAY_SECONDS))
    poller.module._registry.update(dict.fromkeys(rows[::2], DAY_SECONDS))

    stats = await poller.tick()

    assert (stats["rows_due"], stats["rows_unregistered"], stats["polls_fired"]) == (6, 0, 2)
    left = await _next_polls()
    assert [left[d] for d in rows[2:]] == due[2:]
    for _ in range(2):
        Clock.current += timedelta(seconds=30)
        await poller.tick()
    assert [d for d, _, _ in poller.starts] == rows
    assert len(inventory.asked) == 1


async def test_a_new_device_waits_for_the_rows_asked_about_before_it_and_no_longer(
    inventory, poller, monkeypatch
):
    """OPS-POLL-4's bound past one share: with u rows outside the registry due before it,
    a new device's row is asked about, and polled, in tick floor(u / share) + 1."""
    monkeypatch.setattr(poller.module, "UNREGISTERED_ROWS_PER_TICK", 3)
    begin = Clock.current
    rows = await _add_rows([begin - timedelta(seconds=n) for n in range(8, 0, -1)])
    inventory.intervals.update(dict.fromkeys(rows[:7]))
    inventory.intervals[rows[7]] = 60
    waiting = []
    for _ in range(3):
        stats = await poller.tick()
        waiting.append(stats["rows_unregistered"])
        Clock.current += timedelta(seconds=30)
    assert waiting == [8, 5, 1]
    assert [(d, at) for d, at, _ in poller.starts] == [(rows[7], begin + timedelta(seconds=60))]


# --- Writers and failures while inventory is asked ---


@pytest.mark.parametrize("released", [False, True], ids=["booked", "booked_and_released"])
@pytest.mark.parametrize("in_use_interval", [45, 600])
async def test_a_booking_while_inventory_answers_does_not_delay_the_first_poll(
    inventory, poller, monkeypatch, in_use_interval, released
):
    """The booking finds the row put off and pulls it to one in-use interval from now,
    or leaves it when that is later. The row was due before the tick took it, so it is
    polled in this tick, on the tier it has by then."""
    monkeypatch.setattr(settings, "health_poll_in_use_interval_seconds", in_use_interval)
    in_use = timedelta(seconds=in_use_interval)
    (device,) = await _add_rows([Clock.current], poll_tier=TIER_IDLE)
    inventory.intervals[device] = DAY_SECONDS

    async def _book(asked):
        assert (await _next_polls())[device] == Clock.current + REFRESH
        await poller.book(asked)
        if released:
            await poller.module.apply_tier_transition(TestSessionLocal, asked, TIER_IDLE)
        assert (await _next_polls())[device] == Clock.current + min(in_use, REFRESH)

    inventory.before_answer = _book
    await poller.tick()

    assert [d for d, _, _ in poller.starts] == [device]
    async with TestSessionLocal() as db:
        row = await db.get(DeviceHealthStatus, device)
    assert row.poll_tier == (TIER_IDLE if released else TIER_IN_USE)
    interval = timedelta(seconds=DAY_SECONDS) if released else in_use
    assert _as_utc(row.next_poll_at) == Clock.current + interval


@pytest.mark.parametrize("tier", [TIER_IDLE, TIER_IN_USE])
@pytest.mark.parametrize("finished", [True, False], ids=["polled", "claimed"])
async def test_a_row_another_poller_has_meanwhile_is_left_to_it(
    inventory, poller, monkeypatch, finished, tier
):
    """Another writer made the row due and a peer claimed it, or has polled it already:
    its schedule stands and the device is not polled a second time. The peer's tick
    began a moment before this one."""
    monkeypatch.setattr(settings, "health_poll_in_use_interval_seconds", 45)
    (device,) = await _add_rows([Clock.current], poll_tier=tier)
    inventory.intervals[device] = 45
    peer = Poller(TestSessionLocal, [])
    peer_now = Clock.current - timedelta(seconds=1)
    theirs = Clock.current + timedelta(seconds=45) if finished else peer_now + CLAIM_WINDOW

    async def _peer(_asked):
        async with TestSessionLocal() as db:
            await peer.module._make_unregistered_rows_due(db, poller.registry, peer_now)
            assert await peer.module._claim_row(db, device, peer_now)
        if finished:
            await peer.module.fire_poll(TestSessionLocal, device, 45)

    inventory.before_answer = _peer
    stats = await poller.tick()
    assert (stats["polls_fired"], poller.starts) == (0, [])
    assert (await _next_polls())[device] == theirs


@pytest.mark.parametrize("refresh", [300, 900])
@pytest.mark.parametrize("tier", [TIER_IDLE, TIER_IN_USE])
@pytest.mark.parametrize("in_use_interval", [0, 45, 299, 300, 301, 600])
async def test_a_claimed_row_is_left_to_the_peer_whatever_the_in_use_interval(
    inventory, poller, monkeypatch, in_use_interval, tier, refresh
):
    """A claim ends five minutes after the peer's tick began, which can be a time a
    booking writes too, so no distance tells the two apart; `claimed_until` does (issues
    #2276 and #2278). The peer's registry read made the row due (OPS-POLL-16), as its
    tick began a moment before this one."""
    monkeypatch.setattr(settings, "health_poll_in_use_interval_seconds", in_use_interval)
    monkeypatch.setattr(settings, "health_poll_registry_refresh_seconds", refresh)
    (device,) = await _add_rows([Clock.current], poll_tier=tier)
    inventory.intervals[device] = DAY_SECONDS
    peer = Poller(TestSessionLocal, poller.starts)
    peer_now = Clock.current - timedelta(seconds=1)

    async def _claimed(_asked):
        async with TestSessionLocal() as db:
            await peer.module._make_unregistered_rows_due(db, poller.registry, peer_now)
            assert await peer.module._claim_row(db, device, peer_now)

    inventory.before_answer = _claimed
    stats = await poller.tick()

    assert (stats["polls_fired"], poller.starts) == (0, [])
    assert (await _next_polls())[device] == peer_now + CLAIM_WINDOW


@pytest.mark.parametrize("polled_before", [True, False], ids=["polled", "never_polled"])
async def test_a_refresh_by_a_peer_while_inventory_answers_does_not_delay_the_first_poll(
    inventory, poller, polled_before
):
    """A peer reads the registry, which lists the device by now, while this tick has the
    row put off (OPS-POLL-17). The row was due before the tick took it, so its poll starts
    now, once. A row polled before is further away than the interval: the peer pulls it
    closer, and this tick gives the due time back and polls. One never polled the peer
    makes due and polls itself, and this tick leaves it to that poll."""
    (device,) = await _add_rows([Clock.current], last_polled_at=START if polled_before else None)
    inventory.intervals[device] = 60
    peer = Poller(TestSessionLocal, poller.starts)

    async def _refresh(_asked):
        assert (await _next_polls())[device] == Clock.current + REFRESH
        await peer.tick()
        assert (await _next_polls())[device] == Clock.current + timedelta(seconds=60)
        assert [by for _, _, by in poller.starts] == ([] if polled_before else [peer])

    inventory.before_answer = _refresh
    await poller.tick()

    polled_by = poller if polled_before else peer
    assert poller.starts == [(device, Clock.current, polled_by)]


async def test_a_row_a_peer_made_due_earlier_keeps_the_earlier_time(inventory, poller, monkeypatch):
    """Giving a due time back never moves a row later. A peer whose tick began before the
    row came due makes it due as of that tick (OPS-POLL-16), ahead of a registered row,
    and with room for one poll the row keeps that place."""
    monkeypatch.setattr(settings, "health_poll_batch_size", 1)
    begin = Clock.current
    registered_due = begin - timedelta(seconds=10)
    (registered,) = await _add_rows([registered_due])
    (device,) = await _add_rows([begin - timedelta(seconds=5)], poll_tier=TIER_IN_USE)
    inventory.intervals.update({registered: DAY_SECONDS, device: DAY_SECONDS})
    poller.module._registry[registered] = DAY_SECONDS
    peer = Poller(TestSessionLocal, poller.starts)

    async def _made_due(_asked):
        async with TestSessionLocal() as db:
            await peer.module._make_unregistered_rows_due(
                db, poller.registry, begin - timedelta(seconds=20)
            )
        assert (await _next_polls())[device] == begin - timedelta(seconds=20)

    inventory.before_answer = _made_due
    await poller.tick()

    assert [d for d, _, _ in poller.starts] == [device]
    assert (await _next_polls())[registered] == registered_due


class _FailsOnUpdate:
    """A session factory whose `nth` UPDATE raises, as a database that refuses it."""

    def __init__(self, nth: int):
        self.updates = 0

        class _Session(AsyncSession):
            async def execute(session, statement, *args, **kwargs):
                if isinstance(statement, Update):
                    self.updates += 1
                    if self.updates == nth:
                        raise RuntimeError(MARKER)
                return await super().execute(statement, *args, **kwargs)

        self._factory = async_sessionmaker(engine, expire_on_commit=False, class_=_Session)

    def __call__(self):
        return self._factory()


async def test_a_due_time_that_cannot_be_given_back_stops_neither_the_rest_nor_the_tick(
    inventory, poller, caplog
):
    """OPS-POLL-14. The tick's first UPDATE puts both rows off; the second, which gives
    the first of them its due time back, fails. That row waits one refresh and is polled
    then; the other is polled now, and the log names the device and the exception class."""
    rows = await _add_rows([Clock.current - timedelta(seconds=n) for n in (2, 1)])
    inventory.intervals.update(dict.fromkeys(rows, DAY_SECONDS))
    poller.sf = _FailsOnUpdate(nth=2)

    with caplog.at_level(logging.INFO):
        await poller.tick()

    ((polled, _, _),) = poller.starts
    (kept,) = set(rows) - {polled}
    assert (await _next_polls())[kept] == Clock.current + REFRESH
    (record,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert record_extras(record) == {
        "action": "health_row_left_put_off",
        "device_id": str(kept),
        "error_class": "RuntimeError",
    }
    assert MARKER not in caplog.text
    Clock.current += REFRESH
    await poller.tick()
    assert [d for d, _, _ in poller.starts] == [polled, kept]
