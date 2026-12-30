import asyncio
import csv
import io
import logging
import uuid
from collections import defaultdict
from collections.abc import Hashable, Iterable, Sequence, Set
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Self

import httpx
from herd_common.csv_safety import csv_safe_cell
from herd_common.enums import TopologyType
from herd_common.internal_client import InternalTokenAuth, call_service
from herd_common.timeutil import to_utc_instant
from herd_common.upstream_body import (
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_page_total,
    list_walk_pages,
    read_json_body,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.reservation import Reservation, ReservationStatus
from app.schemas.reservation import (
    ActivityReportRow,
    ActivityReportSection,
    DayBucket,
    DeviceBucket,
    DevicePurposeBucket,
    FleetDeviceBucket,
    FleetSection,
    GroupBucket,
    PurposeBucket,
    TopologyTypeBucket,
    UserBucket,
    UserPurposeBucket,
    UtilizationReport,
)
from app.services.activity_service import (
    ACTIVITY_SCOPE,
    ACTIVITY_STATUSES,
    HOUR,
    LedgerByReservation,
    activity_figures,
    ceil_hour,
    ledger_start,
    measured_window,
    real_end,
    report_ledger,
    window_in_report,
)
from app.services.upstream_failure import failure_label, unreachable

logger = logging.getLogger(__name__)

# Literal bucket label for a reservation with no purpose_category AND no AI
# suggestion (issue #646 phase 1, narrowed by phase 2 / ADR 0013 point 9). A
# row with a suggestion but no confirmed category reports under
# by_purpose_suggested instead (keyed by the suggestion's top_category), never
# under this label: a suggestion is progress, not absence.
UNCLASSIFIED_PURPOSE = "unclassified"

# The batch endpoint's request cap (services/cabling/app/schemas/fork.py
# ForkDevicesBatchRequest); the window's reservation ids are chunked to this
# size before each cabling call (issue #646 phase 3, D3).
_TRANSIT_BATCH_CHUNK_SIZE = 500


# The fixed message of a transit lookup whose call to cabling raised.
TRANSIT_GEAR_CALL_FAILED = "cabling /internal/forks/devices/batch could not be called"
# The fixed message of a transit lookup that passed its deadline (issue #2016).
TRANSIT_GEAR_DEADLINE_PASSED = "cabling /internal/forks/devices/batch passed the lookup deadline"

# Issue #2016: each of the report's three walks over another service has one deadline
# over all its requests, since a request's own timeout bounds that request only, and a
# walk of slow but answering requests would hold the report for their sum. At t
# seconds a request a deadline of D seconds holds D / t requests:
# - transit devices: one request per 500 reservations in the window (one for an honest
#   report); 20 seconds hold 200 (100,000 reservations) at 100 milliseconds each.
#   Reaching it is OPS-REPORT-8's 503.
# - the fleet: one page per 500 devices (two for 1,000), at most LIST_WALK_MAX_PAGES
#   (200); 20 seconds hold all 200 at 100 milliseconds a page. Reaching it nulls the
#   fleet as any other failed read (OPS-REPORT-10).
# - user groups: one request per 500 users of the report (one for an honest report);
#   10 seconds hold 100 (50,000 users) at 100 milliseconds each. Reaching it leaves
#   every user Ungrouped (OPS-REPORT-5).
TRANSIT_LOOKUP_DEADLINE_SECONDS = 20.0
FLEET_DEVICE_WALK_DEADLINE_SECONDS = 20.0
USER_GROUPS_LOOKUP_DEADLINE_SECONDS = 10.0


class TransitGearUnavailable(RuntimeError):
    """Cabling was unreachable, returned a non-200, or returned a 200 whose body is
    not an object holding a ``devices`` object (issue #1553), fetching transit
    devices.

    Raised by ``_fetch_transit_devices`` and caught at the router to produce the
    pinned 503 ``{"error": "transit_gear_unavailable"}`` (ADR 0013 phase 3, D4):
    an unreadable path graph must fail closed rather than silently reporting
    zero transit devices, which would look identical to "this reservation truly
    touched nothing but its reserved devices."
    """


def _hours(time_used: timedelta) -> float:
    """The hours of a figure, to four decimals: the one place time becomes hours. Every
    total is added up as time, which is exact, so it does not depend on the order it was
    added in (OPS-REPORT-28)."""
    return round(time_used / HOUR, 4)


def _split_per_day(start: datetime, end: datetime) -> list[tuple[str, timedelta]]:
    """Break [start, end) across UTC midnight boundaries.

    Returns a list of (YYYY-MM-DD, time) tuples, each labeled with its UTC date.
    The caller sums across these. Both bounds are converted to UTC first, so the
    slices are positive, contiguous, split exactly at UTC midnights, and sum to
    ``end - start`` whatever offset either bound carries (issue #1523: reading
    the date fields of a non-UTC value put the first midnight before the start
    and counted hours outside the window).
    """
    start = to_utc_instant(start)
    end = to_utc_instant(end)
    if end <= start:
        return []
    out: list[tuple[str, timedelta]] = []
    cursor = start
    while cursor < end:
        day = cursor.date()
        if day == date.max:
            # 9999-12-31 has no next midnight (computing it overflows), and end is
            # a UTC datetime, so it falls on this day too: the slice runs to end.
            slice_end = end
        else:
            # Next UTC midnight strictly after cursor: cursor is UTC, so its date
            # fields are the UTC date and this midnight is always after it.
            next_midnight = datetime.combine(day + timedelta(days=1), time(), tzinfo=timezone.utc)
            slice_end = min(next_midnight, end)
        # isoformat, not strftime("%Y-%m-%d"): on Python 3.12 strftime does not pad
        # a year before 1000 ("1-01-01"); isoformat always writes four digits.
        out.append((day.isoformat(), slice_end - cursor))
        cursor = slice_end
    return out


async def _cabling_fork_devices_batch(reservation_ids: list[uuid.UUID]) -> httpx.Response:
    """One X-Internal-Token call to POST /internal/forks/devices/batch.

    Built exactly like reservation_service._cabling_fork_call: raises
    RuntimeError on transport failure; a returned Response carries cabling's own
    status so the caller (``_fetch_transit_devices``) decides what a non-200
    means. ``reservation_ids`` must not exceed cabling's 500-id cap; the caller
    is responsible for chunking (issue #646 phase 3, D3).
    """
    try:
        return await call_service(
            settings.cabling_service_url,
            "POST",
            "/internal/forks/devices/batch",
            json_body={"reservation_ids": [str(rid) for rid in reservation_ids]},
            timeout=10.0,
            auth=InternalTokenAuth(
                token=settings.internal_api_token,
                missing_token_message=(
                    "internal_api_token not configured; cannot reach cabling forks"
                ),
            ),
        )
    except httpx.HTTPError as exc:
        raise unreachable("cabling", exc) from exc


async def _fetch_transit_devices(
    reservation_ids: list[uuid.UUID],
) -> dict[uuid.UUID, list[uuid.UUID]]:
    """Chunk reservation_ids by 500 and merge cabling's per-reservation device lists.

    Fails CLOSED: a transport failure, any non-200 response, or a 200 whose body
    is not a JSON object holding a ``devices`` object (issue #1553), from any
    chunk, raises TransitGearUnavailable rather than degrading to an empty
    transit set for the reservations in that chunk (D4). So does a lookup whose
    chunks have not all answered within ``TRANSIT_LOOKUP_DEADLINE_SECONDS`` of its
    start (issue #2016). A reservation absent
    from a successful response's ``devices`` map has no fork and contributes
    nothing.

    Inside a well-formed map each entry is read leniently, so one bad entry
    never hides another reservation's transit devices: a key that is not a UUID
    is ignored, a null device list adds nothing, and a device id string that is
    not a UUID is ignored while the entry's other ids still count. A device list
    that is not a list, and a device id that is not a string, are wrongly typed:
    they are skipped the same way, and the report logs ONE warning
    (``transit_gear_entries_skipped``) with the two counts and no body text.
    """
    if not reservation_ids:
        return {}
    devices: dict[uuid.UUID, list[uuid.UUID]] = {}
    skipped_lists = 0
    skipped_ids = 0
    # One deadline for every chunk's request (issue #2016), set before the first.
    deadline = asyncio.get_running_loop().time() + TRANSIT_LOOKUP_DEADLINE_SECONDS
    for i in range(0, len(reservation_ids), _TRANSIT_BATCH_CHUNK_SIZE):
        chunk = reservation_ids[i : i + _TRANSIT_BATCH_CHUNK_SIZE]
        try:
            async with asyncio.timeout_at(deadline):
                resp = await _cabling_fork_devices_batch(chunk)
        except RuntimeError as exc:
            raise TransitGearUnavailable(TRANSIT_GEAR_CALL_FAILED) from exc
        except TimeoutError:
            raise TransitGearUnavailable(TRANSIT_GEAR_DEADLINE_PASSED) from None
        if resp.status_code != 200:
            raise TransitGearUnavailable(
                f"cabling /internal/forks/devices/batch returned {resp.status_code}"
            )
        try:
            data = read_json_body(resp, expect=object)
        except UpstreamBodyUnusable:
            # Not JSON (a json.JSONDecodeError or a UnicodeDecodeError, both
            # ValueErrors), or nested deeper than the decoder's recursion limit (a
            # RecursionError, which is a RuntimeError): the same closed failure.
            # The shared helper (issue #1577) chains nothing from the decoder.
            raise TransitGearUnavailable(
                "cabling /internal/forks/devices/batch returned a body that does not parse"
            ) from None
        device_map = data.get("devices") if isinstance(data, dict) else None
        if not isinstance(device_map, dict):
            raise TransitGearUnavailable(
                "cabling /internal/forks/devices/batch returned a body that is not an "
                "object with a devices object"
            )
        for rid_str, device_id_strs in device_map.items():
            try:
                rid = uuid.UUID(rid_str)
            except (ValueError, TypeError):
                continue
            if device_id_strs is None:
                device_id_strs = []
            elif not isinstance(device_id_strs, list):
                skipped_lists += 1
                continue
            parsed: list[uuid.UUID] = []
            for did_str in device_id_strs:
                if not isinstance(did_str, str):
                    skipped_ids += 1
                    continue
                try:
                    parsed.append(uuid.UUID(did_str))
                except ValueError:
                    continue
            devices[rid] = parsed
    if skipped_lists or skipped_ids:
        logger.warning(
            "Cabling's transit answer held %d device list(s) and %d device id(s) of the "
            "wrong type; they were skipped",
            skipped_lists,
            skipped_ids,
            extra={
                "action": "transit_gear_entries_skipped",
                "skipped_device_lists": skipped_lists,
                "skipped_device_ids": skipped_ids,
            },
        )
    return devices


@dataclass(frozen=True)
class _CountedStatuses:
    """The statuses whose reservations each part of the report counts; None is every
    status, and an empty set is none."""

    hours: Set[ReservationStatus] | None
    fleet: Set[ReservationStatus] | None
    activity: frozenset[ReservationStatus]

    @property
    def loaded(self) -> Set[ReservationStatus] | None:
        """The statuses the report query loads: every one that some part counts."""
        if self.hours is None or self.fleet is None:
            return None
        return self.hours | self.fleet | self.activity


def _counted_statuses(
    status_filter: list[ReservationStatus] | None,
    fleet_status_filter: list[ReservationStatus] | None,
    activity_status_filter: list[ReservationStatus] | None,
    *,
    with_fleet: bool,
) -> _CountedStatuses:
    """Read the three filters: an empty one is every status, a missing fleet filter is
    `status_filter`, and a report without a fleet section counts no status for it."""
    if fleet_status_filter is None:
        fleet_status_filter = status_filter
    if not with_fleet:
        fleet: Set[ReservationStatus] | None = frozenset()
    else:
        fleet = set(fleet_status_filter) if fleet_status_filter else None
    return _CountedStatuses(
        hours=set(status_filter) if status_filter else None,
        fleet=fleet,
        activity=(
            frozenset(activity_status_filter) & ACTIVITY_STATUSES
            if activity_status_filter
            else ACTIVITY_STATUSES
        ),
    )


def _is_counted(status: ReservationStatus, statuses: Set[ReservationStatus] | None) -> bool:
    return statuses is None or status in statuses


def _checked_window(window_start: datetime, window_end: datetime) -> tuple[datetime, datetime]:
    """The window in UTC (a naive bound is UTC), or ValueError when it is empty or
    longer than `utilization_max_span_days` (0 disables that cap).

    The report query has no LIMIT and no pagination, so without the cap the caller's
    window would decide how many rows are held in memory.
    """
    window_start = to_utc_instant(window_start)
    window_end = to_utc_instant(window_end)
    if window_end <= window_start:
        raise ValueError("window_end must be after window_start")

    max_span_days = settings.utilization_max_span_days
    if max_span_days > 0 and (window_end - window_start) > timedelta(days=max_span_days):
        raise ValueError(
            f"Utilization window cannot exceed {max_span_days} days "
            f"(requested {window_start.isoformat()} to {window_end.isoformat()})"
        )
    return window_start, window_end


async def _load_reservations(
    db: AsyncSession,
    window_start: datetime,
    window_end: datetime,
    statuses: Set[ReservationStatus] | None,
) -> Sequence[Reservation]:
    """The reservations some part of the report may count, each with its devices, in the
    order they were booked, then by id: a total order, so what the report takes from the
    last of several (a user's name, a device's) does not change between two reads.

    A reservation that starts after the window's end but inside the same UTC hour
    still has an hour bucket that starts in the window (OPS-REPORT-19), so the query
    reaches up to the first hour boundary at or after the end; `_use_in_window` skips
    such a row for the hour sections.
    """
    stmt = select(Reservation).where(
        Reservation.end_time > window_start,
        Reservation.start_time < ceil_hour(window_end),
    )
    if statuses is not None:
        stmt = stmt.where(Reservation.status.in_(statuses))
    stmt = stmt.order_by(Reservation.created_at, Reservation.id)
    return (await db.execute(stmt)).scalars().all()


@dataclass(frozen=True)
class _WindowUse:
    """What one reservation adds to every hour section: its time between `start` and
    `end` in the window, its reserved devices, and the lab purpose it counts under."""

    reservation: Reservation
    start: datetime
    end: datetime
    device_ids: list[uuid.UUID]
    purpose: str
    purpose_confirmed: bool

    @property
    def time(self) -> timedelta:
        return self.end - self.start


def _use_in_window(
    r: Reservation, window_start: datetime, window_end: datetime
) -> _WindowUse | None:
    """The reservation's use of the window, or None when it has no hours in it.

    It counts to its real end when it has one (OPS-REPORT-2): a release or cancel
    before `end_time` stops the hours there, and a sweep that completed it after
    `end_time` adds none. The report query selects on the booked window, so a row whose
    real end falls before the window or before its own start is loaded and skipped here.
    """
    start = max(to_utc_instant(r.start_time), window_start)
    end = min(real_end(r.end_time, r.ended_at), window_end)
    if end <= start:
        return None
    purpose, purpose_confirmed = _counted_purpose(r)
    return _WindowUse(
        reservation=r,
        start=start,
        end=end,
        device_ids=_reserved_device_ids(r),
        purpose=purpose,
        purpose_confirmed=purpose_confirmed,
    )


def _reserved_device_ids(r: Reservation) -> list[uuid.UUID]:
    """The reservation's own devices; a value that is not a UUID is skipped."""
    device_ids: list[uuid.UUID] = []
    for raw_id in r.device_ids or []:
        try:
            device_ids.append(uuid.UUID(str(raw_id)))
        except (ValueError, TypeError):
            continue
    return device_ids


def _counted_purpose(r: Reservation) -> tuple[str, bool]:
    """The purpose the reservation counts under, and whether that is confirmed.

    Its category when it has one, `unclassified` when it has neither a category nor an
    AI suggestion, and else the suggestion's top category, which is not confirmed and
    so never counts in the confirmed totals (OPS-REPORT-6).
    """
    if r.purpose_category is not None:
        return r.purpose_category, True
    suggestion = r.purpose_suggestion
    if not suggestion:
        return UNCLASSIFIED_PURPOSE, True
    top_category = suggestion.get("top_category") if isinstance(suggestion, dict) else None
    return top_category or UNCLASSIFIED_PURPOSE, False


class _Tally[Key: Hashable]:
    """Time summed and reservations counted per key, in the order the keys came."""

    def __init__(self) -> None:
        self.time: dict[Key, timedelta] = defaultdict(timedelta)
        self.reservations: dict[Key, int] = defaultdict(int)

    def add(self, key: Key, time_used: timedelta) -> None:
        self.time[key] += time_used
        self.reservations[key] += 1

    def add_device_time(self, key: Key, use: _WindowUse) -> None:
        """Count one reservation, with its time once for each device it reserved."""
        self.add(key, use.time * len(use.device_ids))

    def figures(self, key: Key) -> tuple[int, timedelta]:
        """The key's reservations and time, both 0 for a key never counted."""
        return self.reservations.get(key, 0), self.time.get(key, timedelta())


class _UserHours:
    """`by_user`: each user's reservations and their hours."""

    def __init__(self) -> None:
        self.tally = _Tally[uuid.UUID]()

    def add(self, use: _WindowUse) -> None:
        self.tally.add(use.reservation.user_id, use.time)

    def rows(self, user_names: dict[uuid.UUID, str]) -> list[UserBucket]:
        rows = [
            UserBucket(
                user_id=uid,
                owner_name=user_names.get(uid, ""),
                reservation_count=self.tally.reservations[uid],
                hours=_hours(time_used),
            )
            for uid, time_used in self.tally.time.items()
        ]
        return sorted(rows, key=lambda b: (-b.hours, b.user_id))


class _TopologyTypeHours:
    """`by_topology_type`: the reservations of each topology type and their hours."""

    def __init__(self) -> None:
        self.tally = _Tally[TopologyType]()

    def add(self, use: _WindowUse) -> None:
        self.tally.add(use.reservation.topology_type, use.time)

    def rows(self) -> list[TopologyTypeBucket]:
        rows = [
            TopologyTypeBucket(
                topology_type=topology_type,
                reservation_count=self.tally.reservations[topology_type],
                hours=_hours(time_used),
            )
            for topology_type, time_used in self.tally.time.items()
        ]
        return sorted(rows, key=lambda b: (-b.hours, b.topology_type.value))


class _DayHours:
    """`by_day`: the hours of each UTC day and the reservations that touch it. The split
    names a day once per reservation, so each counts once per day (OPS-REPORT-4)."""

    def __init__(self) -> None:
        self.tally = _Tally[str]()

    def add(self, use: _WindowUse) -> None:
        for day, time_used in _split_per_day(use.start, use.end):
            self.tally.add(day, time_used)

    def rows(self) -> list[DayBucket]:
        return [
            DayBucket(
                day=day,
                reservation_count=self.tally.reservations[day],
                hours=_hours(self.tally.time[day]),
            )
            for day in sorted(self.tally.time)
        ]


class _DeviceHours:
    """`by_device`: the hours each device was reserved, and the hours it was transit
    gear of a reservation that did not reserve it. A row's totals include both; its
    transit fields give the transit share alone (OPS-REPORT-7)."""

    def __init__(self) -> None:
        self.reserved = _Tally[uuid.UUID]()
        self.transit = _Tally[uuid.UUID]()

    def add(self, use: _WindowUse) -> None:
        for device_id in use.device_ids:
            self.reserved.add(device_id, use.time)

    def add_transit(self, use: _WindowUse, transit_ids: set[uuid.UUID]) -> None:
        for device_id in transit_ids:
            self.transit.add(device_id, use.time)

    def rows(self, device_names: dict[uuid.UUID, str]) -> list[DeviceBucket]:
        rows = []
        # The union, so a device that was only transit gear has a row too.
        for device_id in set(self.reserved.time) | set(self.transit.time):
            reservations, reserved = self.reserved.figures(device_id)
            transit_reservations, transit = self.transit.figures(device_id)
            rows.append(
                DeviceBucket(
                    device_id=device_id,
                    reservation_count=reservations + transit_reservations,
                    hours=_hours(reserved + transit),
                    transit_reservations=transit_reservations,
                    transit_hours=_hours(transit),
                    device_name=device_names.get(device_id, ""),
                )
            )
        return sorted(rows, key=lambda b: (-b.hours, b.device_id))


class _PurposeHours:
    """`by_purpose` or `by_purpose_suggested`: the device-hours of each lab purpose, of
    the reservations whose purpose is confirmed or of the others (OPS-REPORT-6)."""

    def __init__(self, *, confirmed: bool) -> None:
        self.confirmed = confirmed
        self.tally = _Tally[str]()

    def add(self, use: _WindowUse) -> None:
        if use.purpose_confirmed is self.confirmed:
            self.tally.add_device_time(use.purpose, use)

    def rows(self) -> list[PurposeBucket]:
        # Over the counts: a reservation with no device counts, with no device-hours.
        rows = [
            PurposeBucket(
                purpose_category=purpose,
                reservations=reservations,
                device_hours=_hours(self.tally.time[purpose]),
            )
            for purpose, reservations in self.tally.reservations.items()
        ]
        return sorted(rows, key=lambda b: (-b.device_hours, b.purpose_category))


class _UserPurposeHours:
    """`by_user_purpose`: the device-hours of each user under each confirmed purpose."""

    def __init__(self) -> None:
        self.tally = _Tally[tuple[uuid.UUID, str]]()

    def add(self, use: _WindowUse) -> None:
        if use.purpose_confirmed:
            self.tally.add_device_time((use.reservation.user_id, use.purpose), use)

    def rows(self, user_names: dict[uuid.UUID, str]) -> list[UserPurposeBucket]:
        rows = [
            UserPurposeBucket(
                user_id=uid,
                purpose_category=purpose,
                reservations=reservations,
                device_hours=_hours(self.tally.time[(uid, purpose)]),
                owner_name=user_names.get(uid, ""),
            )
            for (uid, purpose), reservations in self.tally.reservations.items()
        ]
        return sorted(rows, key=lambda b: (-b.device_hours, b.user_id, b.purpose_category))


class _DevicePurposeHours:
    """`by_device_purpose`: `by_device`'s hours split by confirmed purpose. A reservation
    with only a suggested purpose adds nothing here, reserved or transit."""

    def __init__(self) -> None:
        self.reserved = _Tally[tuple[uuid.UUID, str]]()
        self.transit = _Tally[tuple[uuid.UUID, str]]()

    def add(self, use: _WindowUse) -> None:
        if use.purpose_confirmed:
            for device_id in use.device_ids:
                self.reserved.add((device_id, use.purpose), use.time)

    def add_transit(self, use: _WindowUse, transit_ids: set[uuid.UUID]) -> None:
        if use.purpose_confirmed:
            for device_id in transit_ids:
                self.transit.add((device_id, use.purpose), use.time)

    def rows(self, device_names: dict[uuid.UUID, str]) -> list[DevicePurposeBucket]:
        rows = []
        for key in set(self.reserved.reservations) | set(self.transit.reservations):
            device_id, purpose = key
            reservations, reserved = self.reserved.figures(key)
            transit_reservations, transit = self.transit.figures(key)
            rows.append(
                DevicePurposeBucket(
                    device_id=device_id,
                    purpose_category=purpose,
                    reservations=reservations + transit_reservations,
                    device_hours=_hours(reserved + transit),
                    transit_reservations=transit_reservations,
                    transit_device_hours=_hours(transit),
                    device_name=device_names.get(device_id, ""),
                )
            )
        return sorted(rows, key=lambda b: (-b.device_hours, b.device_id, b.purpose_category))


class _FleetHours:
    """`fleet`: the hours each device was reserved, joined against inventory's device
    list, or no section when there is no list."""

    def __init__(self, fleet_devices: list[dict] | None) -> None:
        self.fleet_devices = fleet_devices
        self.tally = _Tally[uuid.UUID]()

    def add(self, use: _WindowUse) -> None:
        for device_id in use.device_ids:
            self.tally.add(device_id, use.time)

    def section(self, window_start: datetime, window_end: datetime) -> FleetSection | None:
        if self.fleet_devices is None:
            return None
        return _build_fleet_section(
            self.fleet_devices,
            self.tally.time,
            self.tally.reservations,
            window_start,
            window_end,
        )


async def _transit_gear(uses: list[_WindowUse]) -> list[tuple[_WindowUse, set[uuid.UUID]]]:
    """Each reservation's transit gear: the devices its fork's wiring touches that it did
    not reserve (OPS-REPORT-7), from one lookup over all of them. A reservation with no
    device of its own is asked about too: the fork of a booking of dynamic instances
    alone can still touch real gear. Asks nothing of cabling when there is no
    reservation."""
    if not uses:
        return []
    fork_devices = await _fetch_transit_devices([use.reservation.id for use in uses])
    return [
        (use, set(fork_devices.get(use.reservation.id, [])) - set(use.device_ids)) for use in uses
    ]


@dataclass
class _ActivitySums:
    """The `activity` section: per user and per device, [A, R, declared R, cancelled R]
    (OPS-REPORT-20) over the hours of each reservation's measured window that start in
    the report window (OPS-REPORT-19)."""

    window_start: datetime
    window_end: datetime
    statuses: frozenset[ReservationStatus]
    now: datetime
    since: datetime | None
    ledger: LedgerByReservation
    users: dict[uuid.UUID, list[int]] = field(default_factory=dict)
    devices: dict[uuid.UUID, list[int]] = field(default_factory=dict)

    @classmethod
    async def over_window(
        cls,
        db: AsyncSession,
        window_start: datetime,
        window_end: datetime,
        statuses: frozenset[ReservationStatus],
        now: datetime | None,
    ) -> Self:
        """Empty sums with the section's two reads done: the ledger start, then one
        grouped read of the window's ledger rows (none without a ledger start)."""
        now = to_utc_instant(now) if now is not None else datetime.now(timezone.utc)
        since = await ledger_start(db)
        ledger: LedgerByReservation = {}
        if since is not None:
            ledger = await report_ledger(
                db,
                report_start=window_start,
                report_end=window_end,
                since=since,
                now=now,
                statuses=statuses,
            )
        return cls(window_start, window_end, statuses, now, since, ledger)

    def add(self, r: Reservation) -> None:
        if r.status not in self.statuses:
            return
        measured = measured_window(
            status=r.status,
            start_time=r.start_time,
            end_time=r.end_time,
            ended_at=r.ended_at,
            since=self.since,
            now=self.now,
        )
        _add_activity(
            r,
            window_in_report(measured, self.window_start, self.window_end),
            self.ledger.get(r.id, {}),
            self.users,
            self.devices,
        )

    def section(
        self, user_names: dict[uuid.UUID, str], device_names: dict[uuid.UUID, str]
    ) -> ActivityReportSection:
        return ActivityReportSection(
            since=self.since,
            scope=ACTIVITY_SCOPE,
            by_user=_activity_rows(self.users, user_names),
            by_device=_activity_rows(self.devices, device_names),
        )


async def build_utilization_report(
    db: AsyncSession,
    window_start: datetime,
    window_end: datetime,
    status_filter: list[ReservationStatus] | None,
    fleet_status_filter: list[ReservationStatus] | None = None,
    fleet_devices: list[dict] | None = None,
    include_transit: bool = True,
    *,
    activity_status_filter: list[ReservationStatus] | None = None,
    device_names: dict[uuid.UUID, str] | None = None,
    now: datetime | None = None,
) -> UtilizationReport:
    """Aggregate reservation hours over a window: load the reservations once, give each
    to every section's accumulator in one pass, and read the rows off. It is summed here
    and not in SQL: every section takes the same hours, a reservation's overlap with the
    window, and a GROUP BY per section would write that arithmetic out again.

    The hour sections (user, device, topology type, day, purpose) count `status_filter`.
    The fleet section counts `fleet_status_filter`, which may differ: the route defaults
    it to ACTIVE and COMPLETED so usage in flight counts toward utilization, while the
    hour sections default to COMPLETED. The activity section (OPS-REPORT-18) counts the
    statuses of `activity_status_filter` that count activity, every such status when it
    is None, measured at `now`; the route rolls its group rows up
    (`rollup_activity_by_group`).

    `fleet_devices` is inventory's device list (id/name/status dicts); None means
    inventory was unreachable or was not asked, and `report.fleet` stays None.

    `include_transit` makes the device sections INCLUSIVE of transit gear, the switches
    and routers a reservation's fork wiring touched but did not reserve, asked of
    cabling in bulk; False makes no cabling call and leaves the transit fields zero.

    `device_names` is inventory's current name of each device it holds. Every device row
    of every section takes that name, else the one the counted reservations kept for
    the device (`_kept_device_names`), else an empty one (OPS-REPORT-25). Every user row
    of every section takes the one name `_booked_user_names` gives (OPS-REPORT-21).

    Raises ValueError (422 at the router) for a window `_checked_window` refuses, and
    TransitGearUnavailable (503) when cabling cannot answer for the transit gear.
    """
    window_start, window_end = _checked_window(window_start, window_end)
    counted = _counted_statuses(
        status_filter,
        fleet_status_filter,
        activity_status_filter,
        with_fleet=fleet_devices is not None,
    )
    reservations = await _load_reservations(db, window_start, window_end, counted.loaded)
    user_names = _booked_user_names(reservations)
    device_names = _kept_device_names(reservations) | {
        device_id: name for device_id, name in (device_names or {}).items() if name.strip()
    }

    activity = await _ActivitySums.over_window(db, window_start, window_end, counted.activity, now)
    by_user = _UserHours()
    by_topology_type = _TopologyTypeHours()
    by_day = _DayHours()
    by_device = _DeviceHours()
    by_purpose = _PurposeHours(confirmed=True)
    by_purpose_suggested = _PurposeHours(confirmed=False)
    by_user_purpose = _UserPurposeHours()
    by_device_purpose = _DevicePurposeHours()
    hour_sections = (
        by_user,
        by_topology_type,
        by_day,
        by_device,
        by_purpose,
        by_purpose_suggested,
        by_user_purpose,
        by_device_purpose,
    )
    fleet = _FleetHours(fleet_devices)
    uses: list[_WindowUse] = []
    total = timedelta()

    for r in reservations:
        activity.add(r)
        use = _use_in_window(r, window_start, window_end)
        if use is None:
            continue
        if _is_counted(r.status, counted.hours):
            uses.append(use)
            total += use.time
            for section in hour_sections:
                section.add(use)
        if _is_counted(r.status, counted.fleet):
            fleet.add(use)

    if include_transit:
        for use, transit_ids in await _transit_gear(uses):
            by_device.add_transit(use, transit_ids)
            by_device_purpose.add_transit(use, transit_ids)

    return UtilizationReport(
        window_start=window_start,
        window_end=window_end,
        total_hours=_hours(total),
        total_reservations=len(uses),
        by_user=by_user.rows(user_names),
        by_device=by_device.rows(device_names),
        by_purpose=by_purpose.rows(),
        by_purpose_suggested=by_purpose_suggested.rows(),
        by_user_purpose=by_user_purpose.rows(user_names),
        by_device_purpose=by_device_purpose.rows(device_names),
        by_topology_type=by_topology_type.rows(),
        by_day=by_day.rows(),
        fleet=fleet.section(window_start, window_end),
        transit_included=include_transit,
        activity=activity.section(user_names, device_names),
    )


def _booked_user_names(reservations: Iterable[Reservation]) -> dict[uuid.UUID, str]:
    """The name each user of these reservations shows under, in every section: the one on
    the reservation the user booked last, of those that have a name (OPS-REPORT-21). The
    reservations come in the order they were booked (`_load_reservations`)."""
    return {r.user_id: r.owner_name for r in reservations if r.owner_name}


def _kept_device_names(reservations: Iterable[Reservation]) -> dict[uuid.UUID, str]:
    """The name these reservations keep for each of their devices (RES-CREATE-24). A
    device that joined two of them under two names has the later one."""
    joined = sorted(
        (m for r in reservations for m in r.devices if m.device_name),
        key=lambda m: to_utc_instant(m.added_at),
    )
    return {m.device_id: m.device_name for m in joined}


def _add_activity(
    r: Reservation,
    window,
    ledger: dict[uuid.UUID, tuple[int, datetime | None]],
    users: dict[uuid.UUID, list[int]],
    devices: dict[uuid.UUID, list[int]],
) -> None:
    """Add one reservation's figures over its report hours `window` (None: no hour
    of it counts) to the user and device sums (OPS-REPORT-20): A and R from
    `activity_figures`, the declared R when it has a declared long-running test, and
    the cancelled R when it is CANCELLED. A reservation with no reserved device-hour
    adds no row."""
    figures = activity_figures([uuid.UUID(str(d)) for d in r.device_ids], window, ledger)
    if figures.reserved_device_hours == 0:
        return
    declared = r.long_running_declared_at is not None
    cancelled = r.status == ReservationStatus.CANCELLED

    def add(sums: list[int], active: int, reserved: int) -> None:
        sums[0] += active
        sums[1] += reserved
        sums[2] += reserved if declared else 0
        sums[3] += reserved if cancelled else 0

    add(
        users.setdefault(r.user_id, [0, 0, 0, 0]),
        figures.active_device_hours,
        figures.reserved_device_hours,
    )
    for d in figures.devices:
        add(devices.setdefault(d.device_id, [0, 0, 0, 0]), d.active_hours, d.reserved_hours)


def _activity_rows(sums: dict, names: dict) -> list[ActivityReportRow]:
    """The rows of one activity list, in display-name order (code point order),
    then by id, never by a figure (OPS-REPORT-21); `None` (Ungrouped) sorts as an
    empty id."""
    rows = [
        ActivityReportRow(
            id=key,
            name=names.get(key) or "",
            active_device_hours=v[0],
            reserved_device_hours=v[1],
            declared_long_running_device_hours=v[2],
            cancelled_device_hours=v[3],
        )
        for key, v in sums.items()
    ]
    rows.sort(key=lambda row: (row.name, "" if row.id is None else str(row.id)))
    return rows


def rollup_activity_by_group(
    by_user: list[ActivityReportRow],
    user_groups: dict[uuid.UUID, list[tuple[uuid.UUID, str]]],
) -> list[ActivityReportRow]:
    """The activity section's group rows (OPS-REPORT-20): each user's sums added to
    every group the user is in, and a user in none to `Ungrouped`, exactly as
    `rollup_by_group` rolls the hours (OPS-REPORT-5); in display-name order."""
    sums: dict[uuid.UUID | None, list[int]] = {}
    names: dict[uuid.UUID | None, str] = {None: "Ungrouped"}
    for row in by_user:
        groups = user_groups.get(row.id) or [(None, "Ungrouped")]
        for gid, gname in groups:
            total = sums.setdefault(gid, [0, 0, 0, 0])
            total[0] += row.active_device_hours
            total[1] += row.reserved_device_hours
            total[2] += row.declared_long_running_device_hours
            total[3] += row.cancelled_device_hours
            names.setdefault(gid, gname)
    return _activity_rows(sums, names)


def device_names_from_fleet(fleet_devices: list[dict] | None) -> dict[uuid.UUID, str]:
    """Inventory's device names by id, from the fleet device list; empty when
    inventory could not answer. An entry without a usable id is skipped."""
    names: dict[uuid.UUID, str] = {}
    for d in fleet_devices or []:
        try:
            names[uuid.UUID(str(d["id"]))] = str(d.get("name") or "")
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
    return names


def _build_fleet_section(
    fleet_devices: list[dict],
    fleet_device_time: dict[uuid.UUID, timedelta],
    fleet_device_count: dict[uuid.UUID, int],
    window_start: datetime,
    window_end: datetime,
) -> FleetSection:
    """Join reserved hours against the full inventory device list.

    Every inventory device appears, including ones with zero bookings (those
    ARE the idle list). The denominator is the full window for every device:
    device status has no history table, so a downtime-adjusted denominator
    would be invented data; current status ships as a column instead.
    utilization_pct is deliberately not clamped: conflict detection caps it
    at 100 only when CANCELLED/FAILED are excluded, and a value over 100
    under a wider filter is information.

    Devices deleted from inventory but present in reservation history are
    omitted here; they still appear in the by_device section.
    """
    window = window_end - window_start
    buckets: list[FleetDeviceBucket] = []
    total_reserved = timedelta()
    idle = 0
    for d in fleet_devices:
        device_id = _fleet_device_id(d)
        if device_id is None:
            # Issue #1577: the entry's type only, never its text (an upstream value).
            logger.warning(
                "fleet report skipping inventory device with unusable id (a %s)",
                type(d).__name__,
            )
            continue
        reserved = fleet_device_time.get(device_id, timedelta())
        total_reserved += reserved
        if not reserved:
            idle += 1
        buckets.append(
            FleetDeviceBucket(
                device_id=device_id,
                name=str(d.get("name") or ""),
                status=str(d.get("status") or ""),
                reservation_count=fleet_device_count.get(device_id, 0),
                hours=_hours(reserved),
                utilization_pct=round(reserved / window * 100.0, 2) if window else 0.0,
            )
        )
    buckets.sort(key=lambda b: (-b.utilization_pct, b.name))
    # Divided by the window first: a fleet's devices times a window of thousands of years is
    # longer than a timedelta holds.
    fleet_windows = total_reserved / window if window else 0.0
    return FleetSection(
        device_count=len(buckets),
        idle_device_count=idle,
        window_hours=_hours(window),
        total_reserved_hours=_hours(total_reserved),
        utilization_pct=round(fleet_windows / len(buckets) * 100.0, 2) if buckets else 0.0,
        devices=buckets,
    )


def _fleet_device_id(entry: object) -> uuid.UUID | None:
    """The id of one entry of inventory's device list, or None when it has no usable
    one: the one reading the fleet walk counts distinct devices by and the fleet
    section keys its rows by."""
    try:
        return uuid.UUID(str(entry["id"]))  # type: ignore[index]
    except (KeyError, ValueError, TypeError):
        return None


async def fetch_fleet_devices(auth_header: str | None) -> list[dict] | None:
    """Fetch the full device list from inventory for the fleet section.

    Paginates GET /devices with the forwarded admin JWT (an admin caller sees
    every device). Returns None on any failure so the report degrades to
    fleet=null instead of failing outright, matching fetch_user_groups_map
    and fetch_execution_run_count. A 200 whose body does not parse, or is not
    an object holding an `items` list (`PaginatedDeviceResponse`), is such a
    failure (issue #1577), and so is a `total` that is present but is not a
    non-negative JSON integer (`is_page_total`; issue #1977): a boolean reads as
    1 or 0 in Python and a negative number is below any count, so either would
    end the walk after the first full page and report that page as the fleet. An
    absent `total` leaves only the short page to end the walk. Entries inside a
    well-formed list stay lenient (`_build_fleet_section` skips one without a
    usable id). It asks for at most `LIST_WALK_MAX_PAGES` pages (200 of 500, so
    100,000 devices; `list_walk_pages`, issue #1991): when the last is full and does
    not reach `total`, it returns None. A walk not finished within
    `FLEET_DEVICE_WALK_DEADLINE_SECONDS` is cancelled and returns None too (issue
    #2016), never the devices read so far.

    Each device is returned once, and only distinct device ids count toward `total`
    (issue #2021). Inventory lists newest first (`created_at` descending, then `id`), so
    a device created during the walk shifts the rows after it and an honest later page
    repeats one: a device already read is dropped and the walk goes on, reading the
    pushed rows on the pages that follow. An inventory that answers its first page
    again for every `skip` never reaches `total` and is None at the page bound. An entry
    without a usable id is kept but not counted.
    """
    if not auth_header:
        return None
    devices: list[dict] = []
    seen: set[uuid.UUID] = set()
    skip = 0
    limit = 500
    # Read when the walk starts, so the log line names the deadline in force.
    deadline = FLEET_DEVICE_WALK_DEADLINE_SECONDS
    try:
        async with asyncio.timeout(deadline), httpx.AsyncClient(timeout=10.0) as client:
            for _page in list_walk_pages():
                resp = await client.get(
                    f"{settings.inventory_service_url}/devices",
                    params={"skip": skip, "limit": limit},
                    headers={"Authorization": auth_header},
                )
                if resp.status_code != 200:
                    logger.warning(
                        "inventory /devices returned %s while building the fleet report",
                        resp.status_code,
                    )
                    return None
                try:
                    data = read_json_body(resp, expect=dict)
                    items = data.get("items")
                    if not isinstance(items, list):
                        raise UpstreamBodyUnusable(WRONG_FIELD)
                    has_total = "total" in data
                    total = data.get("total")
                    if has_total and not is_page_total(total):
                        raise UpstreamBodyUnusable(WRONG_FIELD)
                except UpstreamBodyUnusable as exc:
                    logger.warning(
                        "inventory /devices answered a body that could not be read (%s) "
                        "while building the fleet report",
                        exc.reason,
                        extra={"action": "fleet_inventory_answer_unusable", "reason": exc.reason},
                    )
                    return None
                for item in items:
                    device_id = _fleet_device_id(item)
                    if device_id is not None:
                        if device_id in seen:
                            continue
                        seen.add(device_id)
                    devices.append(item)
                skip += limit
                if len(items) < limit or (has_total and len(seen) >= total):
                    break
            else:
                # The page bound (LIST_WALK_MAX_PAGES pages of 500, 100,000 devices;
                # issue #1991): a fleet this large means something is wrong (or
                # reporting needs a server-side aggregation rethink).
                logger.warning("fleet report device fetch aborted after %s devices", len(seen))
                return None
    except httpx.HTTPError as exc:
        logger.warning(
            "inventory service unreachable while building the fleet report (%s)",
            failure_label(exc),
        )
        return None
    except TimeoutError:
        logger.warning(
            "inventory /devices was not read within %s seconds while building the fleet report",
            deadline,
            extra={"action": "fleet_inventory_deadline_passed"},
        )
        return None
    return devices


# auth's POST /groups/users/groups takes at most 500 user ids (UserIdsRequest).
USER_GROUPS_BATCH = 500


async def fetch_user_groups_map(
    user_ids: list[uuid.UUID],
    auth_header: str | None,
) -> dict[uuid.UUID, list[tuple[uuid.UUID, str]]]:
    """Look up group memberships for each user via the auth service.

    Returns a dict mapping user_id to a list of (group_id, group_name) tuples.
    Missing or unreachable users resolve to an empty list so the caller can
    bucket them under "Ungrouped" rather than fail the whole report. So does a
    lookup whose batches have not all answered within
    `USER_GROUPS_LOOKUP_DEADLINE_SECONDS` (issue #2016): every user, never the
    groups of the batches that answered.
    """
    empty = {uid: [] for uid in user_ids}
    if not auth_header or not user_ids:
        return empty
    out: dict[uuid.UUID, list[tuple[uuid.UUID, str]]] = {}
    # Read when the lookup starts, so the log line names the deadline in force.
    deadline = USER_GROUPS_LOOKUP_DEADLINE_SECONDS
    try:
        async with asyncio.timeout(deadline), httpx.AsyncClient(timeout=5.0) as client:
            # In batches of auth's own cap (issue #1466): the users of a report are
            # not bounded, and one body naming them all could pass the request body
            # limit or the route's 500-id cap.
            for start in range(0, len(user_ids), USER_GROUPS_BATCH):
                batch = user_ids[start : start + USER_GROUPS_BATCH]
                resp = await client.post(
                    f"{settings.auth_service_url}/groups/users/groups",
                    json={"user_ids": [str(uid) for uid in batch]},
                    headers={"Authorization": auth_header},
                )
                if resp.status_code != 200:
                    logger.warning("auth /groups/users/groups returned %s", resp.status_code)
                    return empty
                try:
                    data = read_json_body(resp, expect=(dict, type(None))) or {}
                except UpstreamBodyUnusable as exc:
                    # Issue #1577: the same open answer as any other failure here
                    # (OPS-REPORT-5), logged by its fixed reason only.
                    logger.warning(
                        "auth /groups/users/groups answered a body that could not be read (%s)",
                        exc.reason,
                    )
                    return empty
                for uid_str, groups in data.items():
                    out[uuid.UUID(uid_str)] = [
                        (uuid.UUID(g["id"]), g.get("name") or "") for g in (groups or [])
                    ]
    except httpx.HTTPError as exc:
        logger.warning(
            "auth service unreachable while fetching user groups (%s)", failure_label(exc)
        )
        return empty
    except TimeoutError:
        logger.warning("auth user groups were not read within %s seconds", deadline)
        return empty
    except Exception as exc:
        logger.warning("unexpected error in fetch_user_groups_map (%s)", type(exc).__name__)
        return empty
    return {uid: out.get(uid, []) for uid in user_ids}


def rollup_by_group(
    by_user: list[UserBucket],
    user_groups: dict[uuid.UUID, list[tuple[uuid.UUID, str]]],
) -> list[GroupBucket]:
    hours: dict[uuid.UUID | None, float] = defaultdict(float)
    counts: dict[uuid.UUID | None, int] = defaultdict(int)
    names: dict[uuid.UUID | None, str] = {None: "Ungrouped"}
    for bucket in by_user:
        groups = user_groups.get(bucket.user_id) or []
        if not groups:
            hours[None] += bucket.hours
            counts[None] += bucket.reservation_count
            continue
        # A user can be in multiple groups; double-counting is intentional
        # so each group's line reflects its members' full usage.
        for gid, gname in groups:
            hours[gid] += bucket.hours
            counts[gid] += bucket.reservation_count
            names.setdefault(gid, gname)
    buckets = [
        GroupBucket(
            group_id=gid,
            group_name=names.get(gid) or "",
            reservation_count=counts[gid],
            hours=round(hours[gid], 4),
        )
        for gid in hours
    ]
    return sorted(buckets, key=lambda b: (-b.hours, "" if b.group_id is None else str(b.group_id)))


# Execution's run initiators (its `RunInitiator`, CFG-RUN-10) the report names. The
# headline run count leaves out HERD's own device checks; the polls are counted on
# their own (OPS-REPORT-12, issue #1937).
HEALTH_POLL_INITIATOR = "health_poll"
DEVICE_CHECK_INITIATOR = "device_check"
RUN_COUNT_EXCLUDED_INITIATORS = (HEALTH_POLL_INITIATOR, DEVICE_CHECK_INITIATOR)


async def _fetch_run_total(
    window_start: datetime,
    window_end: datetime,
    auth_header: str | None,
    initiator_params: dict[str, list[str]],
    label: str,
    unusable_action: str,
) -> int | None:
    """Ask execution's `GET /runs` for the `total` of the runs created in the window
    that `initiator_params` keeps, with the caller's token and 5 seconds.

    Returns None without a token, when execution is unreachable or answers a
    non-200, or when it answers a 200 whose body does not parse or is not an object
    (issue #1577), or whose `total` is absent or not a JSON integer at or above 0
    (`is_page_total`, issue #1990): a negative number, a JSON number with a fraction or
    an exponent (`7.0`), and `true` or `false` are not, though Python counts a bool as
    an int. `label` names the count in the log lines (`run-count`, `health-poll
    run-count`), and `unusable_action` is the `action` of the line logged, by reason
    alone, for a body or a `total` that cannot be used.
    """
    if not auth_header:
        return None
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"{settings.execution_service_url}/runs",
                params={
                    "created_after": window_start.isoformat(),
                    "created_before": window_end.isoformat(),
                    "limit": 1,
                    **initiator_params,
                },
                headers={"Authorization": auth_header},
            )
    except httpx.HTTPError as exc:
        logger.warning(
            "execution service unreachable for %s lookup (%s)", label, failure_label(exc)
        )
        return None
    if resp.status_code != 200:
        logger.warning("execution %s returned %s", label, resp.status_code)
        return None
    try:
        data = read_json_body(resp, expect=dict)
        total = data.get("total")
        if not is_page_total(total):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except UpstreamBodyUnusable as exc:
        # Issue #1577: a 200 that does not parse or is not an object is the same
        # null as an execution that cannot answer (OPS-REPORT-12); so is one whose
        # `total` is not a count (issue #1990).
        logger.warning(
            "execution %s answered a body that could not be read (%s)",
            label,
            exc.reason,
            extra={"action": unusable_action, "reason": exc.reason},
        )
        return None
    return total


async def fetch_execution_run_count(
    window_start: datetime,
    window_end: datetime,
    auth_header: str | None,
) -> int | None:
    """The number of runs created in the window that HERD's own health polls and
    device checks did not start (OPS-REPORT-12): execution's `GET /runs` with
    `exclude_initiator=health_poll&exclude_initiator=device_check`.

    None when execution cannot answer, as `_fetch_run_total` says; the report
    remains useful either way and the caller decides how to render a None.
    """
    return await _fetch_run_total(
        window_start,
        window_end,
        auth_header,
        {"exclude_initiator": list(RUN_COUNT_EXCLUDED_INITIATORS)},
        "run-count",
        "execution_run_count_unusable",
    )


async def fetch_health_poll_run_count(
    window_start: datetime,
    window_end: datetime,
    auth_header: str | None,
) -> int | None:
    """The number of runs the health poll created in the window (OPS-REPORT-12):
    execution's `GET /runs` with `initiator=health_poll`. None when execution cannot
    answer, as `_fetch_run_total` says."""
    return await _fetch_run_total(
        window_start,
        window_end,
        auth_header,
        {"initiator": [HEALTH_POLL_INITIATOR]},
        "health-poll run-count",
        "health_poll_run_count_unusable",
    )


def report_to_csv(report: UtilizationReport, section: str) -> str:
    """Render one section of a UtilizationReport as CSV text.

    Supported sections: "user", "device", "fleet", "purpose", "user_purpose",
    "device_purpose", "purpose_suggested", "activity". "template" is a client-side rollup
    because it requires joining against the inventory service. "fleet"
    requires report.fleet to be populated; the route turns an unpopulated
    fleet into a 503 before calling this. The purpose sections (issue #646
    phase 1, "purpose_suggested" added phase 2) are standalone sections
    rather than an added column on "user"/"device": a user or device can span
    multiple purpose categories, so a per-user or per-device row cannot carry
    a single category value without losing information. "device" and
    "device_purpose" gained transit_reservations/transit_hours (transit_
    device_hours on the latter) columns in phase 3 (ADR 0013), and both a
    device_name, as "user_purpose" an owner_name, in issue #2150; each new column
    is the last one, so the existing columns keep their positions.
    """
    buf = io.StringIO()
    writer = csv.writer(buf)
    if section == "user":
        writer.writerow(["user_id", "owner_name", "hours", "reservation_count"])
        for b in report.by_user:
            # issue #910: owner_name is free text (a local username or an
            # LDAP username, neither checked against a formula-safe
            # character set); hours/reservation_count are formatted
            # numbers, never quoted.
            writer.writerow(
                [str(b.user_id), csv_safe_cell(b.owner_name), f"{b.hours:.4f}", b.reservation_count]
            )
    elif section == "device":
        writer.writerow(
            [
                "device_id",
                "hours",
                "reservation_count",
                "transit_reservations",
                "transit_hours",
                "device_name",
            ]
        )
        for b in report.by_device:
            writer.writerow(
                [
                    str(b.device_id),
                    f"{b.hours:.4f}",
                    b.reservation_count,
                    b.transit_reservations,
                    f"{b.transit_hours:.4f}",
                    csv_safe_cell(b.device_name),
                ]
            )
    elif section == "fleet":
        if report.fleet is None:
            raise ValueError("fleet section is not populated on this report")
        writer.writerow(
            ["device_id", "name", "status", "hours", "utilization_pct", "reservation_count"]
        )
        for b in report.fleet.devices:
            # issue #910: name is the admin-written device name (free text);
            # status is a fixed enumeration, never quoted.
            writer.writerow(
                [
                    str(b.device_id),
                    csv_safe_cell(b.name),
                    b.status,
                    f"{b.hours:.4f}",
                    f"{b.utilization_pct:.2f}",
                    b.reservation_count,
                ]
            )
    elif section == "purpose":
        writer.writerow(["purpose_category", "reservations", "device_hours"])
        for b in report.by_purpose:
            writer.writerow([b.purpose_category, b.reservations, f"{b.device_hours:.4f}"])
    elif section == "user_purpose":
        writer.writerow(
            ["user_id", "purpose_category", "reservations", "device_hours", "owner_name"]
        )
        for b in report.by_user_purpose:
            writer.writerow(
                [
                    str(b.user_id),
                    b.purpose_category,
                    b.reservations,
                    f"{b.device_hours:.4f}",
                    csv_safe_cell(b.owner_name),
                ]
            )
    elif section == "device_purpose":
        writer.writerow(
            [
                "device_id",
                "purpose_category",
                "reservations",
                "device_hours",
                "transit_reservations",
                "transit_device_hours",
                "device_name",
            ]
        )
        for b in report.by_device_purpose:
            writer.writerow(
                [
                    str(b.device_id),
                    b.purpose_category,
                    b.reservations,
                    f"{b.device_hours:.4f}",
                    b.transit_reservations,
                    f"{b.transit_device_hours:.4f}",
                    csv_safe_cell(b.device_name),
                ]
            )
    elif section == "purpose_suggested":
        writer.writerow(["purpose_category", "reservations", "device_hours"])
        for b in report.by_purpose_suggested:
            writer.writerow([b.purpose_category, b.reservations, f"{b.device_hours:.4f}"])
    elif section == "activity":
        # Issue #1946, OPS-REPORT-22: the user rows, then the group rows, then the
        # device rows, each in the section's own order. `name` is free text (an owner
        # name, a group name, a device name) and is neutralized; the Ungrouped row has
        # an empty id.
        writer.writerow(
            [
                "scope",
                "id",
                "name",
                "active_device_hours",
                "reserved_device_hours",
                "declared_long_running_device_hours",
                "of_which_cancelled_device_hours",
            ]
        )
        activity = report.activity
        scoped = []
        if activity is not None:
            scoped = [
                ("user", activity.by_user),
                ("group", activity.by_group),
                ("device", activity.by_device),
            ]
        for scope, rows in scoped:
            for row in rows:
                writer.writerow(
                    [
                        scope,
                        "" if row.id is None else str(row.id),
                        csv_safe_cell(row.name),
                        f"{row.active_device_hours:.4f}",
                        f"{row.reserved_device_hours:.4f}",
                        f"{row.declared_long_running_device_hours:.4f}",
                        f"{row.cancelled_device_hours:.4f}",
                    ]
                )
    else:
        raise ValueError(f"Unsupported CSV section: {section}")
    return buf.getvalue()
