"""Activity through HERD: attribution, the ledger, and the figures (issue #1944,
RES-ACTIVITY-1 to RES-ACTIVITY-5, RES-ACTIVITY-7, RES-ACTIVITY-9).

The invariant: for a reservation r, R(r) = |D(r)| x |H(r)| and A(r) = the (device,
hour) pairs of D(r) x H(r) in which a counted event was attributed to r; A <= R, the
same event twice changes nothing. The property test at the end checks both against a
brute-force count over random reservations and events; the tests before it pin each
edge on its own.
"""

from __future__ import annotations

import random
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.models.activity_ledger import ActivityLedgerStart, DeviceActivityHour
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.services.activity_service import (
    ACTIVITY_STATUSES,
    activity_figures,
    attributed_reservations,
    hour_bucket,
    in_real_window,
    measured_window,
    record_activity,
    reservation_activity,
)
from herd_common.activity import ActivityEvent, ActivityKind
from sqlalchemy import select, update

from tests._harness import TestSessionLocal

UTC = timezone.utc
T10 = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
SINCE = datetime(2026, 1, 1, tzinfo=UTC)

# Every status, classified: does a reservation in it ever count activity?
COUNTS = {
    ReservationStatus.PENDING: False,
    ReservationStatus.PENDING_PROVISION: False,
    ReservationStatus.ACTIVE: True,
    ReservationStatus.COMPLETED: True,
    ReservationStatus.CANCELLED: True,
    ReservationStatus.FAILED: False,
}


def test_every_status_is_classified():
    assert set(COUNTS) == set(ReservationStatus)
    assert ACTIVITY_STATUSES == {s for s, counts in COUNTS.items() if counts}


def _event(device: uuid.UUID, at: datetime, reservation: uuid.UUID | None = None) -> ActivityEvent:
    return ActivityEvent(
        event_id=uuid.uuid4(),
        device_id=device,
        reservation_id=reservation,
        kind=ActivityKind.RUN_USER,
        occurred_at=at,
    )


async def _reservation(
    devices: list[uuid.UUID],
    start: datetime,
    end: datetime,
    *,
    status: ReservationStatus = ReservationStatus.COMPLETED,
    ended_at: datetime | None = None,
) -> uuid.UUID:
    rid = uuid.uuid4()
    async with TestSessionLocal() as s:
        s.add(
            Reservation(
                id=rid,
                user_id=uuid.uuid4(),
                owner_name="owner",
                device_ids=devices,
                topology_type=TopologyType.PHYSICAL,
                purpose="activity",
                start_time=start,
                end_time=end,
                status=status,
                ended_at=ended_at,
            )
        )
        await s.commit()
    return rid


async def _record(event: ActivityEvent) -> list[uuid.UUID]:
    async with TestSessionLocal() as s:
        written = await record_activity(s, event)
        await s.commit()
    return written


async def _rows() -> list[tuple]:
    async with TestSessionLocal() as s:
        rows = (await s.execute(select(DeviceActivityHour))).scalars().all()
    return sorted(
        (
            r.reservation_id,
            r.device_id,
            hour_bucket(r.hour_start),
            r.first_at.replace(tzinfo=UTC),
            r.last_at.replace(tzinfo=UTC),
        )
        for r in rows
    )


# --- buckets and windows (RES-ACTIVITY-1, RES-ACTIVITY-4) ---------------------------


def test_the_last_instant_of_an_hour_and_the_next_hour_are_different_buckets():
    assert hour_bucket(datetime(2026, 6, 1, 10, 59, 59, 999999, tzinfo=UTC)) == T10
    assert hour_bucket(datetime(2026, 6, 1, 11, 0, tzinfo=UTC)) == T10 + timedelta(hours=1)


def test_a_bucket_is_the_utc_hour_of_an_offset_time():
    at = datetime(2026, 6, 1, 12, 30, tzinfo=timezone(timedelta(hours=2, minutes=30)))
    assert hour_bucket(at) == T10
    assert hour_bucket(at).tzinfo is UTC


def test_the_real_window_is_half_open_and_ends_at_the_earlier_end():
    end = T10 + timedelta(hours=3)
    assert in_real_window(T10, T10, end, None)
    assert not in_real_window(T10 - timedelta(microseconds=1), T10, end, None)
    assert in_real_window(end - timedelta(microseconds=1), T10, end, None)
    assert not in_real_window(end, T10, end, None)
    released = T10 + timedelta(hours=1)
    assert in_real_window(released - timedelta(microseconds=1), T10, end, released)
    assert not in_real_window(released, T10, end, released)
    # An ended_at after end_time (a late sweep) never widens the window.
    assert not in_real_window(end, T10, end, end + timedelta(hours=1))


def _window(**overrides):
    fields = {
        "status": ReservationStatus.COMPLETED,
        "start_time": T10,
        "end_time": T10 + timedelta(hours=1),
        "ended_at": None,
        "since": SINCE,
        "now": T10 + timedelta(days=1),
        **overrides,
    }
    return measured_window(**fields)


def test_a_window_ending_exactly_on_the_hour_has_no_bucket_for_that_hour():
    window = _window(end_time=T10 + timedelta(hours=1))
    assert (window.first_hour, window.hours) == (T10, 1)
    window = _window(end_time=T10 + timedelta(hours=1, microseconds=1))
    assert window.hours == 2


def test_a_window_starting_mid_hour_has_that_hours_bucket():
    window = _window(start_time=T10 + timedelta(minutes=30))
    assert (window.first_hour, window.hours) == (T10, 1)


@pytest.mark.parametrize("status", list(ReservationStatus))
def test_only_a_counting_status_is_measured(status):
    assert (_window(status=status) is not None) is COUNTS[status]


def test_a_cancel_before_the_start_gives_an_empty_window():
    assert _window(status=ReservationStatus.CANCELLED, ended_at=T10 - timedelta(minutes=5)) is None
    assert _window(status=ReservationStatus.CANCELLED, ended_at=T10) is None


def test_a_reservation_that_ended_before_the_ledger_start_is_not_measured():
    assert _window(since=T10 + timedelta(hours=1)) is None
    window = _window(since=T10 + timedelta(minutes=20))
    assert (window.start, window.first_hour, window.hours) == (
        T10 + timedelta(minutes=20),
        T10,
        1,
    )


def test_an_active_reservation_counts_its_current_partial_hour():
    window = _window(
        status=ReservationStatus.ACTIVE,
        end_time=T10 + timedelta(days=1),
        now=T10 + timedelta(hours=2, minutes=1),
    )
    assert (window.end, window.hours) == (T10 + timedelta(hours=2, minutes=1), 3)


def test_no_ledger_start_measures_nothing():
    assert _window(since=None) is None


# --- attribution (RES-ACTIVITY-2, RES-ACTIVITY-3) -----------------------------------


async def test_an_event_at_the_start_counts_and_one_at_the_real_end_does_not():
    device = uuid.uuid4()
    end = T10 + timedelta(hours=2)
    rid = await _reservation([device], T10, end)
    assert await _record(_event(device, T10, rid)) == [rid]
    assert await _record(_event(device, end, rid)) == []
    assert await _record(_event(device, end - timedelta(microseconds=1))) == [rid]


async def test_an_event_after_an_early_release_does_not_count():
    device = uuid.uuid4()
    released = T10 + timedelta(minutes=40)
    rid = await _reservation([device], T10, T10 + timedelta(hours=5), ended_at=released)
    assert await _record(_event(device, released, rid)) == []
    assert await _record(_event(device, released + timedelta(hours=1))) == []
    assert await _record(_event(device, released - timedelta(seconds=1), rid)) == [rid]


@pytest.mark.parametrize("status", [s for s, counts in COUNTS.items() if not counts])
async def test_a_row_that_never_held_its_devices_is_never_attributed(status):
    device = uuid.uuid4()
    rid = await _reservation([device], T10, T10 + timedelta(hours=1), status=status)
    at = T10 + timedelta(minutes=5)
    assert await _record(_event(device, at, rid)) == []
    assert await _record(_event(device, at)) == []
    assert await _rows() == []


async def test_a_named_reservation_counts_alone_with_no_fallback_search():
    device = uuid.uuid4()
    other = await _reservation([device], T10, T10 + timedelta(hours=1))
    named_elsewhere = await _reservation([uuid.uuid4()], T10, T10 + timedelta(hours=1))
    at = T10 + timedelta(minutes=5)
    # The named reservation does not hold the device: nothing, not `other`.
    assert await _record(_event(device, at, named_elsewhere)) == []
    # An unknown reservation: nothing.
    assert await _record(_event(device, at, uuid.uuid4())) == []
    assert await _rows() == []
    assert await _record(_event(device, at, other)) == [other]


async def test_a_non_exclusive_device_in_two_overlapping_reservations_counts_for_both():
    device = uuid.uuid4()
    first = await _reservation([device], T10, T10 + timedelta(hours=2))
    second = await _reservation(
        [device],
        T10 + timedelta(hours=1),
        T10 + timedelta(hours=3),
        status=ReservationStatus.ACTIVE,
    )
    at = T10 + timedelta(hours=1, minutes=30)
    assert sorted(await _record(_event(device, at))) == sorted([first, second])
    # Named: only the named one.
    assert await _record(_event(device, at, second)) == [second]
    hour = T10 + timedelta(hours=1)
    assert await _rows() == sorted([(first, device, hour, at, at), (second, device, hour, at, at)])


async def test_attribution_reads_one_statement_of_this_schema_only():
    """One read, and the set of tables it names is exactly `reservations` and
    `reservation_devices`: the order the join is written in is free, a second table of
    the service's metadata or a second statement is not."""
    import re

    from app.database import Base
    from sqlalchemy import event as sa_event

    from tests._harness import engine

    device = uuid.uuid4()
    rid = await _reservation([device], T10, T10 + timedelta(hours=1))
    statements: list[str] = []

    def record(conn, cursor, statement, *args):
        statements.append(statement)

    sa_event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        async with TestSessionLocal() as s:
            assert await attributed_reservations(s, _event(device, T10)) == [rid]
    finally:
        sa_event.remove(engine.sync_engine, "before_cursor_execute", record)
    (statement,) = statements
    tables = {table.name for table in Base.metadata.tables.values()}
    named = {name for name in tables if re.search(rf"(?<![\w.]){re.escape(name)}(?!\w)", statement)}
    assert named == {"reservations", "reservation_devices"}, statement


# --- the idempotent write (RES-ACTIVITY-5) ------------------------------------------


async def test_the_same_event_twice_leaves_one_row_unchanged():
    device = uuid.uuid4()
    rid = await _reservation([device], T10, T10 + timedelta(hours=2))
    at = T10 + timedelta(minutes=10)
    event = _event(device, at, rid)
    await _record(event)
    first = await _rows()
    await _record(event)
    assert await _rows() == first == [(rid, device, T10, at, at)]


async def test_events_in_one_hour_keep_the_earliest_and_the_latest():
    device = uuid.uuid4()
    rid = await _reservation([device], T10, T10 + timedelta(hours=2))
    middle, early, late = (T10 + timedelta(minutes=m) for m in (30, 5, 59))
    for at in (middle, early, late, middle):
        await _record(_event(device, at))
    assert await _rows() == [(rid, device, T10, early, late)]
    await _record(_event(device, T10 + timedelta(hours=1)))
    assert len(await _rows()) == 2


async def test_another_reservations_rows_are_untouched():
    device = uuid.uuid4()
    mine = await _reservation([device], T10, T10 + timedelta(hours=1))
    theirs = await _reservation([device], T10 + timedelta(hours=1), T10 + timedelta(hours=2))
    theirs_at = T10 + timedelta(hours=1, minutes=10)
    await _record(_event(device, theirs_at))
    before = await _rows()
    for minutes in range(0, 60, 7):
        await _record(_event(device, T10 + timedelta(minutes=minutes)))
    assert [r for r in await _rows() if r[0] == theirs] == before
    assert {r[0] for r in await _rows()} == {mine, theirs}


async def test_a_deleted_reservation_takes_its_rows_with_it():
    """The foreign key cascades on PostgreSQL; on SQLite the ORM's delete does not
    reach the rows, so this pins the declared rule on the model."""
    fk = next(iter(DeviceActivityHour.__table__.c.reservation_id.foreign_keys))
    assert (fk.column.table.name, fk.ondelete) == ("reservations", "CASCADE")


# --- the figures (RES-ACTIVITY-7, RES-ACTIVITY-9) -----------------------------------


async def _set_since(since: datetime) -> None:
    async with TestSessionLocal() as s:
        await s.execute(update(ActivityLedgerStart).values(started_at=since))
        await s.commit()


async def _figures(rid: uuid.UUID, now: datetime):
    async with TestSessionLocal() as s:
        reservation = await s.get(Reservation, rid)
        return await reservation_activity(s, reservation, now=now)


async def test_the_ledger_start_row_exists_on_a_schema_create_all_built():
    async with TestSessionLocal() as s:
        rows = (await s.execute(select(ActivityLedgerStart))).scalars().all()
    assert [r.id for r in rows] == [1]


async def test_a_removed_device_stops_counting_and_an_added_one_counts_every_hour():
    """RES-ACTIVITY-9, the known limit: R and A use the current device set."""
    await _set_since(SINCE)
    kept, removed, added = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rid = await _reservation([kept, removed], T10, T10 + timedelta(hours=3))
    for device in (kept, removed):
        await _record(_event(device, T10 + timedelta(minutes=5)))
    async with TestSessionLocal() as s:
        reservation = await s.get(Reservation, rid)
        reservation.device_ids = [kept, added]
        await s.commit()
    since, figures = await _figures(rid, T10 + timedelta(days=1))
    assert since == SINCE
    assert (figures.reserved_device_hours, figures.active_device_hours) == (6, 1)
    assert [(d.device_id, d.reserved_hours, d.active_hours) for d in figures.devices] == sorted(
        [(kept, 3, 1), (added, 3, 0)], key=lambda t: str(t[0])
    )
    # The removed device's row is still stored.
    assert removed in {r[1] for r in await _rows()}


def test_the_figures_count_only_the_current_device_set():
    """`activity_figures` is pure: a ledger entry for a device outside the set counts
    nothing, whatever the read handed it."""
    kept, foreign = uuid.uuid4(), uuid.uuid4()
    window = _window(end_time=T10 + timedelta(hours=2))
    last = T10 + timedelta(minutes=9)
    figures = activity_figures([kept], window, {kept: (1, last), foreign: (2, last)})
    assert (figures.reserved_device_hours, figures.active_device_hours) == (2, 1)
    assert [(d.device_id, d.active_hours, d.last_activity_at) for d in figures.devices] == [
        (kept, 1, last)
    ]
    empty = activity_figures([kept], None, {kept: (1, last)})
    assert (empty.reserved_device_hours, empty.active_device_hours) == (0, 0)
    assert empty.devices[0].last_activity_at is None


async def test_rows_outside_the_window_are_not_counted():
    """A row in an hour before `since` or after the real end counts nothing, so A
    stays within R even for rows the window no longer covers."""
    device = uuid.uuid4()
    rid = await _reservation([device], T10, T10 + timedelta(hours=4))
    for hours in (0, 1, 2, 3):
        await _record(_event(device, T10 + timedelta(hours=hours, minutes=1)))
    await _set_since(T10 + timedelta(hours=1, minutes=30))
    async with TestSessionLocal() as s:
        await s.execute(
            update(Reservation)
            .where(Reservation.id == rid)
            .values(ended_at=T10 + timedelta(hours=3))
        )
        await s.commit()
    _since, figures = await _figures(rid, T10 + timedelta(days=1))
    # W = [11:30, 13:00): hours 11 and 12.
    assert (figures.window.hours, figures.active_device_hours) == (2, 2)
    (device_figures,) = figures.devices
    assert device_figures.last_activity_at == T10 + timedelta(hours=2, minutes=1)


# --- the property: A <= R, and A is the brute-force count ---------------------------


def _brute_force_hours(start, end, ended_at, since, now) -> list[datetime]:
    """The UTC hours [h, h + 1) that meet W, by walking hour by hour."""
    w_start = max(start, since)
    w_end = min(end if ended_at is None else min(end, ended_at), now)
    if w_start >= w_end:
        return []
    hours = []
    h = w_start.replace(minute=0, second=0, microsecond=0)
    while h < w_end:
        if h + timedelta(hours=1) > w_start:
            hours.append(h)
        h += timedelta(hours=1)
    return hours


@pytest.mark.parametrize("seed", range(12))
async def test_active_never_exceeds_reserved_and_equals_a_brute_force_count(seed):
    rng = random.Random(seed)
    base = datetime(2026, 6, 1, tzinfo=UTC)
    since = base + timedelta(minutes=rng.randrange(0, 600))
    now = base + timedelta(minutes=rng.randrange(600, 1800))
    await _set_since(since)
    devices = [uuid.uuid4() for _ in range(4)]
    reservations = []
    for _ in range(5):
        start = base + timedelta(minutes=rng.randrange(0, 1500), seconds=rng.randrange(60))
        end = start + timedelta(minutes=rng.randrange(1, 900))
        status = rng.choice(list(ReservationStatus))
        ended_at = (
            start + timedelta(minutes=rng.randrange(-30, 900)) if rng.random() < 0.5 else None
        )
        if status not in (
            ReservationStatus.COMPLETED,
            ReservationStatus.CANCELLED,
            ReservationStatus.FAILED,
        ):
            ended_at = None
        held = rng.sample(devices, rng.randrange(1, len(devices) + 1))
        rid = await _reservation(held, start, end, status=status, ended_at=ended_at)
        reservations.append((rid, set(held), start, end, status, ended_at))
    events = []
    for _ in range(60):
        at = base + timedelta(minutes=rng.randrange(0, 2000), microseconds=rng.randrange(10**6))
        device = rng.choice(devices)
        named = rng.choice([None, None, rng.choice(reservations)[0], uuid.uuid4()])
        events.append(_event(device, at, named))
    for event in events + events[:10]:
        await _record(event)

    for rid, held, start, end, status, ended_at in reservations:
        _since, figures = await _figures(rid, now)
        expected_active: set[tuple] = set()
        hours = []
        if status in ACTIVITY_STATUSES:
            hours = _brute_force_hours(start, end, ended_at, since, now)
            for event in events:
                real_end = end if ended_at is None else min(end, ended_at)
                if (
                    event.device_id in held
                    and event.reservation_id in (None, rid)
                    and start <= event.occurred_at < real_end
                    and hour_bucket(event.occurred_at) in hours
                ):
                    expected_active.add((event.device_id, hour_bucket(event.occurred_at)))
        assert figures.reserved_device_hours == len(held) * len(hours)
        assert figures.active_device_hours == len(expected_active)
        assert figures.active_device_hours <= figures.reserved_device_hours
        for device_figures in figures.devices:
            assert device_figures.active_hours <= device_figures.reserved_hours == len(hours)
