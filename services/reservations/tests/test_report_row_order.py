"""The utilization report does not depend on the order its reservations are read in
(issues #2475 and #2539): OPS-REPORT-21 and OPS-REPORT-28.

Every total is added up as time, which is exact, and turned into hours once; and a user
shows under one name in every section, the one on the reservation booked last that has one.
test_report_row_order_live_pg.py proves the same on PostgreSQL, whose order an update
changes.
"""

import csv
import io
import itertools
import random
import uuid
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from unittest.mock import AsyncMock, patch

import pytest
from app.models.activity_ledger import ActivityLedgerStart
from app.models.reservation import (
    Reservation,
    ReservationDevice,
    ReservationStatus,
    TopologyType,
)
from app.services.reporting_service import (
    _load_reservations,
    build_utilization_report,
    report_to_csv,
    rollup_by_group,
)
from sqlalchemy import delete, update

from tests._harness import TestSessionLocal

START = datetime(2026, 4, 1, tzinfo=timezone.utc)
END = START + timedelta(days=10)
BOOKED = START - timedelta(days=30)
USER, OTHER = uuid.UUID(int=1), uuid.UUID(int=2)
DEVICE, SWITCH = uuid.UUID(int=11), uuid.UUID(int=12)
CSV_SECTIONS = [
    "user",
    "device",
    "fleet",
    "purpose",
    "user_purpose",
    "device_purpose",
    "purpose_suggested",
    "activity",
]


def _reservation(n: int, *, start=START, lasts=timedelta(hours=1), booked=0, **more):
    return Reservation(
        id=uuid.UUID(int=n),
        topology_type=TopologyType.PHYSICAL,
        start_time=start,
        end_time=start + lasts,
        created_at=BOOKED + timedelta(hours=booked),
        **{
            "user_id": USER,
            "owner_name": "alice",
            "device_ids": [str(DEVICE)],
            "purpose_category": "dev",
            "status": ReservationStatus.COMPLETED,
            **more,
        },
    )


async def _store(rows) -> None:
    async with TestSessionLocal() as db:
        await db.execute(update(ActivityLedgerStart).values(started_at=BOOKED))
        for row in rows:
            db.add(row)
            await db.flush()
        await db.commit()


async def _report():
    """The statuses the route asks for when the caller names none (OPS-REPORT-3)."""
    fleet = [{"id": str(DEVICE), "name": "fw", "status": "AVAILABLE"}]
    completed, active = ReservationStatus.COMPLETED, ReservationStatus.ACTIVE
    async with TestSessionLocal() as db:
        return await build_utilization_report(
            db, START, END, [completed], [active, completed], fleet, now=END
        )


# --- Figures ---------------------------------------------------------------------------

# Together 12.78 seconds, exactly 0.00355 hours: halfway between two values of the fourth
# decimal, which a sum of floats rounds up or down by the order it is added in.
SECONDS = (4.279349, 1.978348, 6.522303)


@pytest.mark.parametrize("order", list(itertools.permutations(range(3))), ids=str)
@pytest.mark.parametrize("confirmed", [True, False], ids=["confirmed", "suggested"])
async def test_a_total_on_a_half_is_one_value_in_every_section_and_order(order, confirmed):
    purpose = (
        {} if confirmed else {"purpose_category": None, "purpose_suggestion": {"top_category": "x"}}
    )
    await _store(
        _reservation(place + 1, lasts=timedelta(seconds=SECONDS[row]), booked=place, **purpose)
        for place, row in enumerate(order)
    )
    touched = {uuid.UUID(int=n): [SWITCH] for n in (1, 2, 3)}
    with patch(
        "app.services.reporting_service._fetch_transit_devices", AsyncMock(return_value=touched)
    ):
        report = await _report()

    one = 0.0036
    assert report.total_hours == one
    assert [b.hours for b in (*report.by_user, *report.by_topology_type, *report.by_day)] == [
        one
    ] * 3
    assert {(b.device_id, b.hours, b.transit_hours) for b in report.by_device} == {
        (DEVICE, one, 0.0),
        (SWITCH, one, one),
    }
    assert (report.fleet.total_reserved_hours, report.fleet.devices[0].hours) == (one, one)
    purposes = report.by_purpose if confirmed else report.by_purpose_suggested
    assert [b.device_hours for b in purposes] == [one]
    if confirmed:
        assert [b.device_hours for b in report.by_user_purpose] == [one]
        assert {b.device_id: b.device_hours for b in report.by_device_purpose} == {
            DEVICE: one,
            SWITCH: one,
        }
    for section in ("user", "device", "fleet"):
        assert "0.0036" in report_to_csv(report, section)


async def test_a_device_reserved_by_one_and_crossed_by_another_is_rounded_once():
    """Two tenths of a second each way: 0.0001 hours each, and 0.0001 together."""
    short = timedelta(seconds=0.2)
    await _store([_reservation(1, lasts=short), _reservation(2, lasts=short, device_ids=[])])
    touched = {uuid.UUID(int=2): [DEVICE]}
    with patch(
        "app.services.reporting_service._fetch_transit_devices", AsyncMock(return_value=touched)
    ):
        report = await _report()
    [device], [by_purpose] = report.by_device, report.by_device_purpose
    assert (device.reservation_count, device.hours, device.transit_hours) == (2, 0.0001, 0.0001)
    assert (by_purpose.device_hours, by_purpose.transit_device_hours) == (0.0001, 0.0001)


def _whole(report) -> tuple:
    """All a reader is given: the JSON body and every CSV."""
    report.by_group = rollup_by_group(report.by_user, {})
    return (
        report.model_dump_json(),
        *(report_to_csv(report, section) for section in CSV_SECTIONS),
    )


async def test_any_order_gives_the_same_report_and_each_figure_is_the_exact_one():
    """Sixty reservations with ends to the microsecond, read in twelve orders; the figures
    are compared with sums of fractions."""
    rng = random.Random(2539)
    users, devices = [uuid.UUID(int=n) for n in (1, 2, 3)], [uuid.UUID(int=n) for n in (11, 12)]
    rows = [
        {
            "start": START + timedelta(microseconds=rng.randrange(8 * 86400 * 10**6)),
            "lasts": timedelta(microseconds=rng.randrange(1, 40 * 3600 * 10**6)),
            "user_id": rng.choice(users),
            "device_ids": [str(d) for d in rng.sample(devices, rng.randrange(3))],
            "purpose_category": rng.choice(["dev", "qa"]),
        }
        for _ in range(60)
    ]

    def exact(chosen, times=lambda row: 1) -> Fraction:
        micros = sum(times(row) * (row["lasts"] // timedelta(microseconds=1)) for row in chosen)
        return Fraction(micros, 3600 * 10**6)

    seen = set()
    for _ in range(12):
        rng.shuffle(rows)
        async with TestSessionLocal() as db:
            await db.execute(delete(ReservationDevice))
            await db.execute(delete(Reservation))
            await db.commit()
        # The id is the place in the order: the rows themselves carry no id in a figure.
        await _store(_reservation(n + 1, booked=n, **row) for n, row in enumerate(rows))
        report = await _report()
        seen.add(_whole(report))

    assert len(seen) == 1
    near = Fraction(1, 20_000) + Fraction(1, 10**9)
    assert abs(Fraction(report.total_hours) - exact(rows)) <= near
    for bucket in report.by_user:
        mine = [row for row in rows if row["user_id"] == bucket.user_id]
        assert abs(Fraction(bucket.hours) - exact(mine)) <= near
        assert bucket.reservation_count == len(mine)
    for bucket in report.by_device:
        its = [row for row in rows if str(bucket.device_id) in row["device_ids"]]
        assert abs(Fraction(bucket.hours) - exact(its)) <= near
    for bucket in report.by_purpose:
        its = [row for row in rows if row["purpose_category"] == bucket.purpose_category]
        devices_of = exact(its, times=lambda row: len(row["device_ids"]))
        assert abs(Fraction(bucket.device_hours) - devices_of) <= near
    assert len(report.by_day) >= 9
    for bucket in report.by_day:
        day = datetime.fromisoformat(f"{bucket.day}T00:00:00+00:00")
        in_day = [
            {
                "lasts": min(row["start"] + row["lasts"], day + timedelta(days=1))
                - max(row["start"], day)
            }
            for row in rows
        ]
        in_day = [part for part in in_day if part["lasts"] > timedelta(0)]
        assert abs(Fraction(bucket.hours) - exact(in_day)) <= near
        assert bucket.reservation_count == len(in_day)


async def test_the_reservations_come_in_the_order_they_were_booked_then_by_id():
    """Whatever order they were stored in, and whatever they start at."""
    booked = {5: 1, 2: 3, 9: 0, 4: 1, 7: 2}
    await _store(
        _reservation(n, booked=hour, start=END - timedelta(hours=10 * hour + 1))
        for n, hour in booked.items()
    )
    async with TestSessionLocal() as db:
        loaded = await _load_reservations(db, START, END, None)
    assert [r.id.int for r in loaded] == [9, 4, 5, 7, 2]


# --- The name of a user ---------------------------------------------------------------------

LATER = START + timedelta(days=5)
NAMES = {
    # Each reservation: the hour it was booked, its start, its name, and its status.
    "the one booked last": (
        [(0, START, "old", "COMPLETED"), (1, LATER, "new", "COMPLETED")],
        "new",
    ),
    "the one booked last, though it starts first": (
        [(0, LATER, "old", "COMPLETED"), (1, START, "new", "COMPLETED")],
        "new",
    ),
    "the last that has one": (
        [
            (0, START, "older", "COMPLETED"),
            (1, START, "old", "COMPLETED"),
            (2, START, "", "ACTIVE"),
        ],
        "old",
    ),
    "one another section counts": (
        [(0, START, "old", "COMPLETED"), (1, START, "new", "ACTIVE")],
        "new",
    ),
    "none has one": ([(0, START, "", "COMPLETED"), (1, START, "", "COMPLETED")], ""),
    "booked at one instant: the higher id": (
        [(0, START, "first", "COMPLETED"), (0, START, "second", "COMPLETED")],
        "second",
    ),
}


@pytest.mark.parametrize("stored_backwards", [False, True])
@pytest.mark.parametrize("case", NAMES)
async def test_a_user_shows_under_one_name_in_every_section(case, stored_backwards):
    bookings, name = NAMES[case]
    rows = [
        _reservation(n + 1, booked=hour, start=start, owner_name=owner, status=status)
        for n, (hour, start, owner, status) in enumerate(bookings)
    ]
    rows.append(_reservation(90, booked=9, user_id=OTHER, owner_name="bob"))
    await _store(reversed(rows) if stored_backwards else rows)

    report = await _report()

    assert {b.user_id: b.owner_name for b in report.by_user} == {USER: name, OTHER: "bob"}
    assert {b.user_id: b.owner_name for b in report.by_user_purpose} == {USER: name, OTHER: "bob"}
    assert {b.id: b.name for b in report.activity.by_user} == {USER: name, OTHER: "bob"}
    for section, key in (("user", "user_id"), ("user_purpose", "user_id"), ("activity", "id")):
        lines = csv.DictReader(io.StringIO(report_to_csv(report, section)))
        column = "name" if section == "activity" else "owner_name"
        assert {line[column] for line in lines if line[key] == str(USER)} == {name}


async def test_a_reservation_outside_the_window_or_uncounted_gives_no_name():
    await _store(
        [
            _reservation(1, booked=0, owner_name="counted"),
            _reservation(2, booked=1, owner_name="before", start=START - timedelta(days=2)),
            _reservation(3, booked=2, owner_name="failed", status=ReservationStatus.FAILED),
        ]
    )
    report = await _report()
    assert [b.owner_name for b in report.by_user] == ["counted"]
