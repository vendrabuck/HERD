"""Activity through HERD: attribution, the ledger write, and the figures (issue #1944).

Everything here reads and writes the reservations schema only: no call to another
service, no cross-schema join.

- Attribution (RES-ACTIVITY-1 to RES-ACTIVITY-3): an event counts for a reservation
  whose status is ACTIVE, COMPLETED, or CANCELLED, whose device set holds the event's
  device, and whose real window `[start_time, real_end)` holds the event's time;
  `real_end` is the earlier of `end_time` and `ended_at` when `ended_at` is set. An
  event naming a reservation counts for that reservation only, or for none; an event
  naming none counts for every reservation that matches.
- The bucket (RES-ACTIVITY-4): the event's UTC instant truncated to the hour.
- The write (RES-ACTIVITY-5): one INSERT ... ON CONFLICT per attributed reservation,
  keeping the earliest `first_at` and the latest `last_at`; no counter, so the same
  event delivered twice changes nothing.
- A fork save (RES-ACTIVITY-10, issue #1945): the devices of cabling's `released` and
  `built` delta that the saved reservation counts activity for, judged by the same
  conditions as an event naming that reservation (RES-ACTIVITY-2), each written for
  that reservation alone at the save's time.
- The figures (RES-ACTIVITY-7): for a reservation, `W = [max(start_time, since),
  min(real_end, now))`, `H` the UTC hours that meet `W`, `D` its current device set;
  reserved device-hours `R = |D| x |H|`, active device-hours `A` = the ledger rows with
  a device in `D` and an hour in `H`, so `A <= R`.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from herd_common.activity import ActivityEvent
from herd_common.timeutil import to_utc_instant
from sqlalchemy import func, or_, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.activity_ledger import LEDGER_START_ID, ActivityLedgerStart, DeviceActivityHour
from app.models.reservation import Reservation, ReservationDevice, ReservationStatus

# The statuses whose reservation held its devices in use: a PENDING,
# PENDING_PROVISION, or FAILED row never did (RES-ACTIVITY-1).
ACTIVITY_STATUSES = frozenset(
    {ReservationStatus.ACTIVE, ReservationStatus.COMPLETED, ReservationStatus.CANCELLED}
)
HOUR = timedelta(hours=1)
# The fixed `scope` of every activity answer (RES-ACTIVITY-8).
ACTIVITY_SCOPE = "activity through HERD; sessions opened directly on a device are not seen"


def real_end(end_time: datetime, ended_at: datetime | None) -> datetime:
    """The end of the reservation's real window, in UTC: the earlier of `end_time` and
    `ended_at` when `ended_at` is set, else `end_time`."""
    end = to_utc_instant(end_time)
    if ended_at is None:
        return end
    return min(end, to_utc_instant(ended_at))


def in_real_window(
    at: datetime, start_time: datetime, end_time: datetime, ended_at: datetime | None
) -> bool:
    """Whether `at` is in the half-open real window `[start_time, real_end)`."""
    at = to_utc_instant(at)
    return to_utc_instant(start_time) <= at < real_end(end_time, ended_at)


def hour_bucket(at: datetime) -> datetime:
    """The UTC hour `at` falls in, as the aware instant the hour starts."""
    return to_utc_instant(at).replace(minute=0, second=0, microsecond=0)


def _counting_holders(at: datetime, *columns):
    """`columns` and the window columns of every (reservation, device) pair whose
    reservation counts activity (RES-ACTIVITY-1) and whose booked window holds `at`:
    `reservations` joined to `reservation_devices`, the status and booked-window
    conditions in SQL. The caller narrows it and applies the real end per row."""
    return (
        select(*columns, Reservation.start_time, Reservation.end_time, Reservation.ended_at)
        .join(ReservationDevice, ReservationDevice.reservation_id == Reservation.id)
        .where(Reservation.status.in_(ACTIVITY_STATUSES))
        .where(Reservation.start_time <= at)
        .where(Reservation.end_time > at)
    )


async def attributed_reservations(db: AsyncSession, event: ActivityEvent) -> list[uuid.UUID]:
    """The reservations `event` counts for (RES-ACTIVITY-2, RES-ACTIVITY-3), by id.

    One indexed read of `reservations` joined to `reservation_devices` on the event's
    device (and its reservation, when it names one), the status and booked-window
    conditions in SQL; the real end is then applied per row. An event naming a
    reservation that does not match gets an empty list, never a search of the others.
    """
    at = event.occurred_at
    query = (
        _counting_holders(at, Reservation.id)
        .where(ReservationDevice.device_id == event.device_id)
        .order_by(Reservation.id)
    )
    if event.reservation_id is not None:
        query = query.where(Reservation.id == event.reservation_id)
    rows = (await db.execute(query)).all()
    return [
        row.id for row in rows if in_real_window(at, row.start_time, row.end_time, row.ended_at)
    ]


def _upsert(dialect: str, values: dict):
    """One INSERT ... ON CONFLICT on the ledger's primary key that keeps the earliest
    `first_at` and the latest `last_at` (`least`/`greatest` on PostgreSQL, the
    two-argument `min`/`max` on SQLite)."""
    table = DeviceActivityHour.__table__
    if dialect == "postgresql":
        stmt = postgresql.insert(table).values(**values)
        earliest, latest = func.least, func.greatest
    else:
        stmt = sqlite.insert(table).values(**values)
        earliest, latest = func.min, func.max
    return stmt.on_conflict_do_update(
        index_elements=[table.c.reservation_id, table.c.device_id, table.c.hour_start],
        set_={
            "first_at": earliest(table.c.first_at, stmt.excluded.first_at),
            "last_at": latest(table.c.last_at, stmt.excluded.last_at),
        },
    )


async def _write_hour(
    db: AsyncSession, *, reservation_id: uuid.UUID, device_id: uuid.UUID, at: datetime
) -> None:
    """One ledger upsert (RES-ACTIVITY-5) for `device_id` in `reservation_id` at `at`,
    in its UTC hour (RES-ACTIVITY-4)."""
    await db.execute(
        _upsert(
            db.bind.dialect.name,
            {
                "reservation_id": reservation_id,
                "device_id": device_id,
                "hour_start": hour_bucket(at),
                "first_at": at,
                "last_at": at,
            },
        )
    )


async def record_activity(db: AsyncSession, event: ActivityEvent) -> list[uuid.UUID]:
    """Write `event` into the ledger of every reservation it counts for, one upsert
    each, in `db`'s transaction (the caller commits); returns those reservations."""
    reservation_ids = await attributed_reservations(db, event)
    for reservation_id in reservation_ids:
        await _write_hour(
            db, reservation_id=reservation_id, device_id=event.device_id, at=event.occurred_at
        )
    return reservation_ids


def fork_delta_devices(released: list[dict], built: list[dict]) -> set[uuid.UUID]:
    """Every `device_a_id` and `device_b_id` of the `released` and `built` entries of a
    save answer (`ForkConnectionDelta`) that is a UUID string. A value of any other
    shape names no device of any reservation, so it is left out."""
    devices: set[uuid.UUID] = set()
    for entry in [*released, *built]:
        for key in ("device_a_id", "device_b_id"):
            value = entry.get(key)
            if not isinstance(value, str):
                continue
            try:
                devices.add(uuid.UUID(value))
            except ValueError:
                continue
    return devices


async def record_fork_save_activity(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    *,
    released: list[dict],
    built: list[dict],
    at: datetime,
) -> list[uuid.UUID]:
    """Write the fork save of `reservation_id` at `at` into its ledger (RES-ACTIVITY-10):
    one upsert per device of the save's delta (`fork_delta_devices`) that the
    reservation holds and counts activity for at `at`, by the conditions an event
    naming the reservation meets (RES-ACTIVITY-2): its status counts activity, its
    device set holds the device, and its real window holds `at`. A device on the path
    that is not one of the reservation's own (a transit switch) is not written. No
    other reservation is read or written. In `db`'s transaction (the caller commits);
    returns the devices written, in id order. A delta naming no device reads nothing."""
    candidates = fork_delta_devices(released, built)
    if not candidates:
        return []
    rows = (
        await db.execute(
            _counting_holders(at, ReservationDevice.device_id)
            .where(Reservation.id == reservation_id)
            .where(ReservationDevice.device_id.in_(candidates))
            .order_by(ReservationDevice.device_id)
        )
    ).all()
    written = [
        row.device_id
        for row in rows
        if in_real_window(at, row.start_time, row.end_time, row.ended_at)
    ]
    for device_id in written:
        await _write_hour(db, reservation_id=reservation_id, device_id=device_id, at=at)
    return written


@dataclass(frozen=True)
class MeasuredWindow:
    """`W = [start, end)` and the UTC hours that meet it: `hours` of them, the first
    starting at `first_hour`."""

    start: datetime
    end: datetime
    first_hour: datetime
    hours: int


def measured_window(
    *,
    status: ReservationStatus,
    start_time: datetime,
    end_time: datetime,
    ended_at: datetime | None,
    since: datetime | None,
    now: datetime,
) -> MeasuredWindow | None:
    """The window the figures count over, or None when nothing is measured: a status
    outside `ACTIVITY_STATUSES`, no ledger start, or an empty `W`."""
    if status not in ACTIVITY_STATUSES or since is None:
        return None
    start = max(to_utc_instant(start_time), to_utc_instant(since))
    end = min(real_end(end_time, ended_at), to_utc_instant(now))
    if start >= end:
        return None
    first_hour = hour_bucket(start)
    return MeasuredWindow(
        start=start, end=end, first_hour=first_hour, hours=math.ceil((end - first_hour) / HOUR)
    )


@dataclass(frozen=True)
class DeviceFigures:
    device_id: uuid.UUID
    reserved_hours: int
    active_hours: int
    last_activity_at: datetime | None


@dataclass(frozen=True)
class ActivityFigures:
    window: MeasuredWindow | None
    reserved_device_hours: int
    active_device_hours: int
    devices: list[DeviceFigures]


def activity_figures(
    device_ids: list[uuid.UUID],
    window: MeasuredWindow | None,
    ledger: dict[uuid.UUID, tuple[int, datetime | None]],
) -> ActivityFigures:
    """R and A for the device set `device_ids` over `window`, from `ledger`: per
    device, the number of its rows with an hour in `H` and their latest `last_at`.
    A device of the ledger outside `device_ids` counts nothing. The devices are listed
    in the order of their ids, never by activity."""
    hours = window.hours if window is not None else 0
    devices = []
    for device_id in sorted(set(device_ids), key=str):
        active, last = ledger.get(device_id, (0, None)) if window is not None else (0, None)
        devices.append(
            DeviceFigures(
                device_id=device_id,
                reserved_hours=hours,
                active_hours=active,
                last_activity_at=None if last is None else to_utc_instant(last),
            )
        )
    return ActivityFigures(
        window=window,
        reserved_device_hours=hours * len(devices),
        active_device_hours=sum(d.active_hours for d in devices),
        devices=devices,
    )


def ceil_hour(at: datetime) -> datetime:
    """The first UTC hour boundary at or after `at`; in the last hour of year 9999,
    which has no next boundary, the latest representable instant, which no hour
    bucket starts at or after."""
    at = to_utc_instant(at)
    bucket = hour_bucket(at)
    if bucket == at:
        return bucket
    try:
        return bucket + HOUR
    except OverflowError:
        return datetime.max.replace(tzinfo=timezone.utc)


def window_in_report(
    window: MeasuredWindow | None, report_start: datetime, report_end: datetime
) -> MeasuredWindow | None:
    """The hours of `window` that a report over `[report_start, report_end)` counts
    (OPS-REPORT-19): an hour of `H` counts when the instant it starts lies in
    `[report_start, report_end)`. None when no hour of `H` does. The answer's `hours`
    and `first_hour` describe those hours; its `start` and `end` are `W`'s own."""
    if window is None:
        return None
    first = max(window.first_hour, ceil_hour(report_start))
    # H's last hour starts before W's end; an hour starting at or after the report's
    # end is out.
    stop = min(window.end, to_utc_instant(report_end))
    if first >= stop:
        return None
    return MeasuredWindow(
        start=window.start,
        end=window.end,
        first_hour=first,
        hours=math.ceil((stop - first) / HOUR),
    )


def _hour_ends_after(dialect: str, instant):
    """`hour_start + 1 hour > instant` in SQL: the ledger row's hour ends after
    `instant` (interval arithmetic on PostgreSQL; SQLite's `datetime(..., '+1 hour')`,
    whose text compares in the same order as the stored timestamps)."""
    ledger = DeviceActivityHour
    if dialect == "postgresql":
        return ledger.hour_start + HOUR > instant
    return func.datetime(ledger.hour_start, "+1 hour") > instant


def _ledger_counts_query(*, dialect: str, hour_from: datetime, hour_to: datetime):
    """The grouped ledger read the list and the report share: per (reservation,
    device), the rows with an hour in `[hour_from, hour_to)` whose hour meets the
    reservation's real window `[start_time, real_end)` (it ends after `start_time` and
    starts before the real end), with their latest `last_at`.

    The real window is applied in SQL against the reservation's own columns, joined on
    its primary key. Take `hour_from` at or after the hour of `since` and `hour_to` at
    or before `now`, as both callers do, and a reservation whose `W` is not empty: a
    ledger row of it whose `hour_start` is a UTC hour boundary is returned exactly when
    its hour is in `H` (RES-ACTIVITY-7) and in `[hour_from, hour_to)`, so A, counted
    from those rows, never exceeds R. Every writer writes hour-aligned rows: the one
    ledger write, `_write_hour`, under both `record_activity` and
    `record_fork_save_activity`, stores `hour_bucket(at)`. No constraint enforces it,
    and a row that does not start on an hour boundary could be returned beside the
    aligned row of its hour and push A past R. The query does not test that `W` is
    non-empty, so it can return rows of a reservation whose `W` is empty; those count
    for nothing, because `page_activity` reads only the ids of its measured
    reservations and the report gives such a reservation no window (`measured_window`
    answers None, and `activity_figures` counts no row without a window). The join is
    also bounded on the reservations side by the window: `end_time >
    hour_from` and `start_time < ceil_hour(hour_to)`, which every counted row implies
    (its hour starts at or after `hour_from` and before `end_time`; it is a UTC hour
    boundary before `hour_to` that ends after `start_time`), so the planner can reach
    `reservations` through its time indexes instead of reading the whole table. The
    current device set is applied by `activity_figures`."""
    ledger = DeviceActivityHour
    return (
        select(
            ledger.reservation_id,
            ledger.device_id,
            func.count(),
            func.max(ledger.last_at),
        )
        .join(Reservation, Reservation.id == ledger.reservation_id)
        .where(ledger.hour_start >= hour_from)
        .where(ledger.hour_start < hour_to)
        .where(Reservation.end_time > hour_from)
        .where(Reservation.start_time < ceil_hour(hour_to))
        .where(_hour_ends_after(dialect, Reservation.start_time))
        .where(ledger.hour_start < Reservation.end_time)
        .where(or_(Reservation.ended_at.is_(None), ledger.hour_start < Reservation.ended_at))
        .group_by(ledger.reservation_id, ledger.device_id)
    )


LedgerByReservation = dict[uuid.UUID, dict[uuid.UUID, tuple[int, datetime | None]]]


def _by_reservation(rows) -> LedgerByReservation:
    out: LedgerByReservation = {}
    for reservation_id, device_id, count, last in rows:
        out.setdefault(reservation_id, {})[device_id] = (count, last)
    return out


async def page_activity(
    db: AsyncSession, reservations: list[Reservation], *, now: datetime
) -> tuple[datetime | None, dict[uuid.UUID, ActivityFigures]]:
    """`since` and the figures of every reservation of a list page at `now`
    (RES-ACTIVITY-11): the ledger start read, then ONE grouped ledger read over the
    page's measured reservation ids, never one per row, with those ids on both sides of
    its join (the ledger's and the reservations' primary keys); none when no row of the
    page is measured. Each reservation's figures are exactly what
    `reservation_activity` answers for it."""
    since = await ledger_start(db)
    windows = {
        r.id: measured_window(
            status=r.status,
            start_time=r.start_time,
            end_time=r.end_time,
            ended_at=r.ended_at,
            since=since,
            now=now,
        )
        for r in reservations
    }
    measured_ids = [rid for rid, window in windows.items() if window is not None]
    ledger: LedgerByReservation = {}
    if measured_ids and since is not None:
        rows = await db.execute(
            _ledger_counts_query(
                dialect=db.bind.dialect.name,
                hour_from=hour_bucket(since),
                hour_to=to_utc_instant(now),
            )
            # The page's ids on both sides of the join, so the planner can reach the
            # ledger and `reservations` each through its primary key rather than read
            # the whole of `reservations` (RES-ACTIVITY-11).
            .where(DeviceActivityHour.reservation_id.in_(measured_ids))
            .where(Reservation.id.in_(measured_ids))
        )
        ledger = _by_reservation(rows)
    figures = {
        r.id: activity_figures(
            [uuid.UUID(str(d)) for d in r.device_ids], windows[r.id], ledger.get(r.id, {})
        )
        for r in reservations
    }
    return since, figures


async def report_ledger(
    db: AsyncSession,
    *,
    report_start: datetime,
    report_end: datetime,
    since: datetime,
    now: datetime,
    statuses: frozenset[ReservationStatus],
) -> LedgerByReservation:
    """The ledger rows a report over `[report_start, report_end)` counts (OPS-REPORT-19),
    grouped by reservation and device, in ONE read of the window's hours (the
    `hour_start` index): the rows whose hour starts in the report window, at or after
    the hour of `since`, and before `now`, and meets the reservation's real window, of
    the reservations in `statuses`. The join to `reservations` is bounded by the same
    window (`_ledger_counts_query`)."""
    hour_from = max(ceil_hour(report_start), hour_bucket(since))
    hour_to = min(to_utc_instant(report_end), to_utc_instant(now))
    if hour_from >= hour_to or not statuses:
        return {}
    rows = await db.execute(
        _ledger_counts_query(
            dialect=db.bind.dialect.name, hour_from=hour_from, hour_to=hour_to
        ).where(Reservation.status.in_(sorted(statuses, key=lambda s: s.value)))
    )
    return _by_reservation(rows)


async def ledger_start(db: AsyncSession) -> datetime | None:
    """The instant the ledger began (`activity_ledger_start`), or None without it."""
    started = await db.scalar(
        select(ActivityLedgerStart.started_at).where(ActivityLedgerStart.id == LEDGER_START_ID)
    )
    return None if started is None else to_utc_instant(started)


async def reservation_activity(
    db: AsyncSession, reservation: Reservation, *, now: datetime
) -> tuple[datetime | None, ActivityFigures]:
    """`since` and the figures of `reservation` at `now`: the ledger start read, then
    one read of the ledger filtered by the reservation (the primary key's leading
    column), its device set, and the hours of `W`, grouped by device; none when nothing
    is measured or the device set is empty."""
    since = await ledger_start(db)
    window = measured_window(
        status=reservation.status,
        start_time=reservation.start_time,
        end_time=reservation.end_time,
        ended_at=reservation.ended_at,
        since=since,
        now=now,
    )
    device_ids = [uuid.UUID(str(d)) for d in reservation.device_ids]
    ledger: dict[uuid.UUID, tuple[int, datetime | None]] = {}
    if window is not None and device_ids:
        rows = await db.execute(
            select(
                DeviceActivityHour.device_id,
                func.count(),
                func.max(DeviceActivityHour.last_at),
            )
            .where(DeviceActivityHour.reservation_id == reservation.id)
            .where(DeviceActivityHour.device_id.in_(device_ids))
            .where(DeviceActivityHour.hour_start >= window.first_hour)
            .where(DeviceActivityHour.hour_start < window.end)
            .group_by(DeviceActivityHour.device_id)
        )
        ledger = {row[0]: (row[1], row[2]) for row in rows}
    return since, activity_figures(device_ids, window, ledger)
