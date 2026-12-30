"""Postgres-live proof that the utilization report does not depend on the order PostgreSQL
returns its rows in, nor on a write that lands between its reads (issues #2475 and #2539,
OPS-REPORT-21, OPS-REPORT-28).

An UPDATE that changes no value still moves a row, so a query with no order of its own
returns the same reservations in another order afterwards. Three reservations whose hours
add up to exactly half a unit of the fourth decimal, stored under two names of their user,
are read through both report routes after each of many such updates: every body and every
CSV is the first one, while the rows were seen in several orders.

Then a second actor writes between the report's reads: after the reservations were read and
before the activity ledger is, and after the ledger and before cabling's answer. The hour
sections and the names are those of the one read; the activity section counts the
reservations of that read, and never more hours active than reserved.

Every test runs in a scratch schema of its own (`tests/_scratch_ledger.py`). The strangers'
bookings it holds are outside the report's window.
"""

from __future__ import annotations

import random
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.activity_ledger import ActivityLedgerStart, DeviceActivityHour
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.routers.reservations import bearer_scheme
from app.services import reporting_service
from fastapi.security import HTTPAuthorizationCredentials
from herd_common.pg_live_suite import pg_live_target
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._scratch_ledger import scratch_ledger

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

START = datetime(2026, 4, 1, tzinfo=timezone.utc)
END = START + timedelta(days=2)
USER, DEVICE = uuid.UUID(int=1), uuid.UUID(int=11)
SECONDS = (4.279349, 1.978348, 6.522303)
CSV_SECTIONS = ("user", "device", "fleet", "purpose", "user_purpose", "device_purpose", "activity")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


def _booking(n: int, name: str, seconds: float, **more) -> Reservation:
    return Reservation(
        id=uuid.UUID(int=n),
        user_id=USER,
        owner_name=name,
        device_ids=[str(DEVICE)],
        topology_type=TopologyType.PHYSICAL,
        purpose_category="dev",
        start_time=START + timedelta(hours=n),
        end_time=START + timedelta(hours=n, seconds=seconds),
        created_at=START - timedelta(days=30 - n),
        **{"status": ReservationStatus.COMPLETED, **more},
    )


@pytest.fixture
async def sessions():
    async with scratch_ledger(PG_DSN, "report_order") as ledger:
        async with ledger.sessions() as db:
            await db.execute(update(ActivityLedgerStart).values(started_at=START))
            names = ("old-name", "new-name", "")
            for n, (name, seconds) in enumerate(zip(names, SECONDS, strict=True), start=1):
                db.add(_booking(n, name, seconds))
            await db.commit()
        # With its indexes off PostgreSQL reads the table from its first page to its last,
        # as it may choose to by itself: a row an update moved
        # comes later. An index would give the three by their start time whatever moved.
        engine = ledger.engine(enable_indexscan="off", enable_bitmapscan="off")
        yield async_sessionmaker(engine, expire_on_commit=False)
        await engine.dispose()


@pytest.fixture
async def client(sessions):
    async def _db():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[bearer_scheme] = lambda: HTTPAuthorizationCredentials(
        scheme="Bearer", credentials="t"
    )
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(uuid.UUID(int=99)),
        "username": "admin",
        "role": "admin",
    }
    fleet = [{"id": str(DEVICE), "name": "fw", "status": "AVAILABLE"}]
    routes = "app.routers.reservations."
    with (
        patch(routes + "fetch_fleet_devices", AsyncMock(return_value=fleet)),
        patch(routes + "fetch_user_groups_map", AsyncMock(return_value={})),
        patch(routes + "fetch_execution_run_count", AsyncMock(return_value=0)),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            yield ac
    app.dependency_overrides.clear()


async def _answers(client) -> tuple[str, ...]:
    window = {"start": START.isoformat(), "end": END.isoformat()}
    answers = [await client.get("/reports/utilization", params=window)]
    for section in CSV_SECTIONS:
        params = {**window, "section": section}
        answers.append(await client.get("/reports/utilization.csv", params=params))
    assert [a.status_code for a in answers] == [200] * len(answers), answers[0].text
    return tuple(a.text for a in answers)


async def _stored_order(sessions) -> tuple[int, ...]:
    """The order a query with no order of its own returns the three in."""
    async with sessions() as db:
        ids = await db.scalars(
            text("SELECT id FROM reservations WHERE user_id = :user"), {"user": USER}
        )
        return tuple(i.int for i in ids)


async def test_an_update_that_changes_no_value_changes_no_figure_and_no_name(client, sessions):
    rng = random.Random(2539)
    first, orders = await _answers(client), set()
    assert '"total_hours":0.0036' in first[0]
    assert "new-name" in first[0] and "old-name" not in first[0]
    for _ in range(40):
        async with sessions() as db:
            await db.execute(
                text("UPDATE reservations SET purpose = purpose WHERE id = :id"),
                {"id": uuid.UUID(int=rng.randrange(1, 4))},
            )
            await db.commit()
        orders.add(await _stored_order(sessions))
        assert await _answers(client) == first
    assert len(orders) >= 4, orders


def _ended_early(db):
    return db.execute(
        update(Reservation)
        .where(Reservation.id == uuid.UUID(int=4))
        .values(ended_at=START + timedelta(hours=5), status=ReservationStatus.CANCELLED)
    )


def _renamed(db):
    return db.execute(
        update(Reservation).where(Reservation.user_id == USER).values(owner_name="renamed")
    )


async def _booked(db):
    db.add(_booking(5, "booked-meanwhile", 3600))


def _deleted(db):
    return db.execute(text("DELETE FROM reservations WHERE id = :id"), {"id": uuid.UUID(int=4)})


@pytest.mark.parametrize("write", [_ended_early, _renamed, _booked, _deleted])
@pytest.mark.parametrize("between", ["ledger_start", "report_ledger", "_fetch_transit_devices"])
async def test_a_write_between_the_reads_gives_the_report_of_the_first_read(
    sessions, between, write
):
    """Reservation 4 is active for six hours, with activity in each of them."""
    async with sessions() as db:
        db.add(_booking(4, "active-name", 6 * 3600, status=ReservationStatus.ACTIVE))
        await db.flush()
        for hour in range(4, 10):
            at = START + timedelta(hours=hour)
            db.add(
                DeviceActivityHour(
                    reservation_id=uuid.UUID(int=4),
                    device_id=DEVICE,
                    hour_start=at,
                    first_at=at,
                    last_at=at,
                )
            )
        await db.commit()

    async def report():
        async with sessions() as db:
            return await reporting_service.build_utilization_report(
                db, START, END, [ReservationStatus.COMPLETED, ReservationStatus.ACTIVE], now=END
            )

    before = await report()
    real, written = getattr(reporting_service, between), []

    async def _after_the_write(*args, **kwargs):
        async with sessions() as other:
            await write(other)
            await other.commit()
        written.append(write)
        return await real(*args, **kwargs)

    with patch.object(reporting_service, between, _after_the_write):
        during = await report()

    assert written == [write]
    assert during.model_dump(exclude={"activity"}) == before.model_dump(exclude={"activity"})
    assert {b.owner_name for b in during.by_user} == {"active-name"}
    [row] = during.activity.by_user
    assert row.name == "active-name"
    [was] = before.activity.by_user
    assert row.reserved_device_hours == was.reserved_device_hours
    assert 0 <= row.active_device_hours <= was.active_device_hours <= was.reserved_device_hours
