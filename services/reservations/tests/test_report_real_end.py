"""The utilization report counts a reservation to its real end (issue #1938, OPS-REPORT-2).

Each reservation counts over `[start_time, min(end_time, ended_at))` clipped to the
window, `end_time` alone when `ended_at` is NULL. Pinned here:

- the arithmetic at the edges, on `total_hours` and the reservation count: released one
  second after the start, at one third of the window, exactly at the end; a sweep that
  completed the row after its end (no extra hours); ended exactly at the start or
  before it (zero hours, never negative, not counted); ended before the report window
  opens while booked into it (zero); and the window's own clips on both sides. Every
  row is written in one session and the report built in a new one, so each value
  goes through storage; the stored values are UTC, as every site writes them (an
  `ended_at` at another offset is counted as its instant on Postgres,
  test_reservation_status_cas_live_pg.py, since SQLite drops the offset);
- every section takes the same hours: user, device (reserved and transit), topology
  type, day (split at UTC midnight and summing to the total), group, purpose
  (device-hours), and fleet;
- through the real routes: `PUT /{id}/release` and `DELETE /{id}` each answer the row
  with `ended_at`, and `GET /{id}` reads it back; `GET /reports/utilization` before
  and after an early release.

The builder tests use a private in-memory database (the shape of
test_reporting_edges.py); the route tests use the directory's harness client.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.config import settings
from app.models.reservation import Base, Reservation, ReservationStatus
from app.services.reporting_service import build_utilization_report, rollup_by_group
from herd_common.enums import TopologyType
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tests._harness import TestSessionLocal

WINDOW_START = datetime(2026, 3, 1, tzinfo=timezone.utc)
WINDOW_END = WINDOW_START + timedelta(days=10)
# 22:00 UTC, so a booking of more than two hours crosses a UTC midnight.
START = WINDOW_START + timedelta(days=1, hours=22)
BOOKED = timedelta(hours=3)
USER = uuid.uuid4()
DEVICE_A = uuid.uuid4()
DEVICE_B = uuid.uuid4()
TRANSIT = uuid.uuid4()


@pytest.fixture
async def sessions():
    """A session factory on a private in-memory database. Each test writes its rows in
    one session and builds the report in a new one, so every value the report reads
    has been through storage."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


def _res(
    start: datetime,
    end: datetime,
    ended_at: datetime | None,
    *,
    device_ids: tuple[uuid.UUID, ...] = (DEVICE_A,),
    status: ReservationStatus = ReservationStatus.COMPLETED,
    purpose_category: str | None = None,
) -> Reservation:
    return Reservation(
        id=uuid.uuid4(),
        user_id=USER,
        owner_name="alice",
        device_ids=[str(d) for d in device_ids],
        topology_id=None,
        topology_type=TopologyType.PHYSICAL,
        start_time=start,
        end_time=end,
        ended_at=ended_at,
        status=status,
        purpose_category=purpose_category,
    )


async def _report(db, **kwargs):
    return await build_utilization_report(
        db, WINDOW_START, WINDOW_END, [ReservationStatus.COMPLETED], **kwargs
    )


# (booked start, booked end, ended_at, expected hours, expected reservation count)
_EDGES = {
    "no-real-end-counts-the-booked-window": (START, START + BOOKED, None, 3.0, 1),
    "released-at-one-third": (START, START + BOOKED, START + timedelta(hours=1), 1.0, 1),
    "released-one-second-after-start": (
        START,
        START + BOOKED,
        START + timedelta(seconds=1),
        round(1 / 3600, 4),
        1,
    ),
    "released-exactly-at-end": (START, START + BOOKED, START + BOOKED, 3.0, 1),
    "late-sweep-adds-no-hours": (
        START,
        START + BOOKED,
        START + BOOKED + timedelta(minutes=5),
        3.0,
        1,
    ),
    "ended-exactly-at-start": (START, START + BOOKED, START, 0.0, 0),
    "cancelled-before-start": (START, START + BOOKED, START - timedelta(hours=5), 0.0, 0),
    "ended-before-the-window-while-booked-into-it": (
        WINDOW_START - timedelta(hours=2),
        WINDOW_START + timedelta(hours=2),
        WINDOW_START - timedelta(hours=1),
        0.0,
        0,
    ),
    "ended-inside-the-window-after-starting-before-it": (
        WINDOW_START - timedelta(hours=2),
        WINDOW_START + timedelta(hours=2),
        WINDOW_START + timedelta(hours=1),
        1.0,
        1,
    ),
    "ended-after-the-window-is-clipped-to-it": (
        WINDOW_END - timedelta(hours=1),
        WINDOW_END + timedelta(hours=2),
        WINDOW_END + timedelta(hours=1),
        1.0,
        1,
    ),
    # Every site stores a UTC clock. SQLite keeps a datetime's wall time and drops its
    # offset, so a value written at another offset would come back as a different
    # instant here; that case runs on Postgres, in test_reservation_status_cas_live_pg.py.
    "ended-at-two-hours-in-utc-across-midnight": (
        START,
        START + BOOKED,
        START + timedelta(hours=2),
        2.0,
        1,
    ),
}


@pytest.mark.parametrize("name", sorted(_EDGES))
async def test_a_reservation_counts_to_the_earlier_of_its_booked_and_real_end(sessions, name):
    start, end, ended_at, hours, count = _EDGES[name]
    async with sessions() as db:
        db.add(_res(start, end, ended_at))
        await db.commit()

    async with sessions() as db:
        report = await _report(db)

    assert report.total_hours == hours
    assert report.total_hours >= 0
    assert report.total_reservations == count
    assert [b.hours for b in report.by_user] == ([hours] if count else [])
    assert round(sum(d.hours for d in report.by_day), 4) == hours


async def test_every_section_counts_an_early_release_to_its_real_end(sessions):
    """Booked 22:00 to 04:00 (six hours over two UTC days) on two devices with a
    confirmed category and one transit device on its fork, released at 01:00: three
    hours, two on the first day and one on the second, in every section."""
    row = _res(
        START,
        START + timedelta(hours=6),
        START + timedelta(hours=3),
        device_ids=(DEVICE_A, DEVICE_B),
        purpose_category="training",
    )
    async with sessions() as db:
        db.add(row)
        await db.commit()

    with patch(
        "app.services.reporting_service._fetch_transit_devices",
        new=AsyncMock(return_value={row.id: [DEVICE_A, TRANSIT]}),
    ):
        async with sessions() as db:
            report = await _report(
                db,
                fleet_status_filter=[ReservationStatus.COMPLETED],
                fleet_devices=[
                    {"id": str(d), "name": f"d{i}", "status": "AVAILABLE"}
                    for i, d in enumerate((DEVICE_A, DEVICE_B, TRANSIT))
                ],
            )

    assert report.total_hours == 3.0
    assert [(b.user_id, b.hours) for b in report.by_user] == [(USER, 3.0)]
    assert {(b.topology_type, b.hours) for b in report.by_topology_type} == {
        (TopologyType.PHYSICAL, 3.0)
    }
    assert {d.day: d.hours for d in report.by_day} == {
        START.date().isoformat(): 2.0,
        (START.date() + timedelta(days=1)).isoformat(): 1.0,
    }
    assert {(b.device_id, b.hours, b.transit_hours) for b in report.by_device} == {
        (DEVICE_A, 3.0, 0.0),
        (DEVICE_B, 3.0, 0.0),
        (TRANSIT, 3.0, 3.0),
    }
    assert [(b.purpose_category, b.device_hours) for b in report.by_purpose] == [("training", 6.0)]
    assert [(b.purpose_category, b.device_hours) for b in report.by_user_purpose] == [
        ("training", 6.0)
    ]
    assert {
        (b.device_id, b.device_hours, b.transit_device_hours) for b in report.by_device_purpose
    } == {(DEVICE_A, 3.0, 0.0), (DEVICE_B, 3.0, 0.0), (TRANSIT, 3.0, 3.0)}
    assert report.fleet is not None
    assert report.fleet.total_reserved_hours == 6.0
    assert {(d.device_id, d.hours) for d in report.fleet.devices} == {
        (DEVICE_A, 3.0),
        (DEVICE_B, 3.0),
        (TRANSIT, 0.0),
    }
    groups = rollup_by_group(report.by_user, {USER: [(uuid.uuid4(), "g")]})
    assert [(g.group_name, g.hours) for g in groups] == [("g", 3.0)]


# --- Through the real routes -----------------------------------------------------------

OWNER = {"sub": str(uuid.uuid4()), "username": "owner", "role": "user"}
ADMIN = {"sub": str(uuid.uuid4()), "username": "report-admin", "role": "admin"}
RELEASE_CLOCK = START + timedelta(hours=1)


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return RELEASE_CLOCK if tz is not None else RELEASE_CLOCK.replace(tzinfo=None)


def _as_utc(text: str) -> datetime:
    value = datetime.fromisoformat(text)
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


async def _seed(status: ReservationStatus) -> uuid.UUID:
    async with TestSessionLocal() as db:
        row = _res(START, START + BOOKED, None, status=status)
        row.user_id = uuid.UUID(OWNER["sub"])
        db.add(row)
        await db.commit()
        return row.id


def _ending_seams():
    svc = "app.services.reservation_service"
    return (
        patch(f"{svc}.datetime", _FrozenDatetime),
        patch(f"{svc}._fetch_devices_best_effort", AsyncMock(return_value=[])),
        patch(f"{svc}._archive_reservation_fork_best_effort", AsyncMock()),
    )


@pytest.mark.parametrize("route", ["release", "cancel"])
async def test_release_and_cancel_answer_and_store_the_real_end(make_client, route):
    rid = await _seed(ReservationStatus.ACTIVE)
    client = make_client(OWNER)
    before = await client.get(f"/{rid}")
    assert before.status_code == 200
    assert before.json()["ended_at"] is None

    clock, fetch, archive = _ending_seams()
    with clock, fetch, archive:
        if route == "release":
            ended = await client.put(f"/{rid}/release")
            assert ended.status_code == 200
            assert ended.json()["status"] == "COMPLETED"
            assert _as_utc(ended.json()["ended_at"]) == RELEASE_CLOCK
        else:
            ended = await client.delete(f"/{rid}")
            assert ended.status_code == 204

    after = await client.get(f"/{rid}")
    assert after.status_code == 200
    assert after.json()["status"] == ("COMPLETED" if route == "release" else "CANCELLED")
    assert _as_utc(after.json()["ended_at"]) == RELEASE_CLOCK
    await client.aclose()


async def test_the_report_route_counts_an_early_release_to_its_real_end(make_client, monkeypatch):
    """The same reservation, counted with `status=ACTIVE&status=COMPLETED` before and
    after its release one hour into a three-hour booking: three hours, then one."""
    monkeypatch.setattr(settings, "internal_api_token", "report-internal-token")
    rid = await _seed(ReservationStatus.ACTIVE)
    owner = make_client(OWNER)
    admin_payload = ADMIN
    params = [
        ("start", WINDOW_START.isoformat()),
        ("end", WINDOW_END.isoformat()),
        ("status", "ACTIVE"),
        ("status", "COMPLETED"),
    ]

    async def hours() -> tuple[float, int]:
        admin = make_client(admin_payload)
        with (
            patch("app.routers.reservations.fetch_fleet_devices", AsyncMock(return_value=None)),
            patch("app.routers.reservations.fetch_user_groups_map", AsyncMock(return_value={})),
            patch(
                "app.routers.reservations.fetch_execution_run_count",
                AsyncMock(return_value=None),
            ),
        ):
            resp = await admin.get("/reports/utilization", params=params)
        await admin.aclose()
        assert resp.status_code == 200, resp.text
        body = resp.json()
        return body["total_hours"], body["total_reservations"]

    assert await hours() == (3.0, 1)

    clock, fetch, archive = _ending_seams()
    with clock, fetch, archive:
        owner = make_client(OWNER)
        released = await owner.put(f"/{rid}/release")
        await owner.aclose()
    assert released.status_code == 200

    assert await hours() == (1.0, 1)
