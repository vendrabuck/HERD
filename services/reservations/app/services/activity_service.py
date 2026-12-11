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
from datetime import datetime, timedelta

from herd_common.activity import ActivityEvent
from herd_common.timeutil import to_utc_instant
from sqlalchemy import func, select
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
