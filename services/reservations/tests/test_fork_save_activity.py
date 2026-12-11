"""A fork save cabling accepted is activity through HERD (issue #1945, RES-ACTIVITY-10).

The invariant: a save cabling accepted records, at the one clock read taken when its
answer arrived, exactly the saved reservation's own devices among every `device_a_id`
and `device_b_id` of its `released` and `built` delta, for that reservation alone and
only while the reservation counts activity at that time (RES-ACTIVITY-2); a refused
save, an answer of the wrong shape, and an empty delta record nothing; and recording
can never turn the save into an error or touch the wiring staging, in either order of
failure.

The unit half drives `record_fork_save_activity` on the in-memory harness; the route
half runs `POST /{id}/fork/save` through the real route with cabling's answer stubbed.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.activity_ledger import DeviceActivityHour
from app.models.fork_wiring_ledger import ForkWiringLedger
from app.models.outbox import OutboxEvent
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.routers.reservations import FORK_SAVE_ACTIVITY_FAILED_ACTION, bearer_scheme
from app.services.activity_service import (
    fork_delta_devices,
    hour_bucket,
    record_fork_save_activity,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event as sa_event
from sqlalchemy import select

from tests._harness import TestSessionLocal, engine, override_bearer, override_get_db

UTC = timezone.utc
T10 = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
OWNER = uuid.uuid4()
ADMIN = uuid.uuid4()
MARKER = "activity-failure-marker-4d7e"


async def _reservation(
    devices: list[uuid.UUID],
    start: datetime,
    end: datetime,
    *,
    status: ReservationStatus = ReservationStatus.ACTIVE,
    ended_at: datetime | None = None,
    owner: uuid.UUID = OWNER,
) -> uuid.UUID:
    rid = uuid.uuid4()
    async with TestSessionLocal() as s:
        s.add(
            Reservation(
                id=rid,
                user_id=owner,
                owner_name="owner",
                device_ids=devices,
                topology_type=TopologyType.PHYSICAL,
                purpose="fork save activity",
                start_time=start,
                end_time=end,
                status=status,
                ended_at=ended_at,
            )
        )
        await s.commit()
    return rid


def _wire(a: uuid.UUID, b: uuid.UUID) -> dict:
    """One `ForkConnectionDelta` as cabling answers it."""
    return {
        "device_a_id": str(a),
        "port_a": "eth1",
        "device_b_id": str(b),
        "port_b": "eth2",
        "layer": "L1",
        "physical_connection_id": None,
        "edge_key": None,
    }


async def _record(rid, *, released=(), built=(), at=T10 + timedelta(minutes=20)):
    async with TestSessionLocal() as s:
        written = await record_fork_save_activity(
            s, rid, released=list(released), built=list(built), at=at
        )
        await s.commit()
    return written


async def _rows() -> list[tuple]:
    async with TestSessionLocal() as s:
        rows = (await s.execute(select(DeviceActivityHour))).scalars().all()
    return sorted(
        (r.reservation_id, r.device_id, hour_bucket(r.hour_start), r.first_at.replace(tzinfo=UTC))
        for r in rows
    )


# --- which devices (unit) -------------------------------------------------------------


def test_the_delta_devices_are_both_ends_of_every_released_and_built_entry():
    a, b, c, d = (uuid.uuid4() for _ in range(4))
    assert fork_delta_devices([_wire(a, b)], [_wire(c, d), _wire(a, d)]) == {a, b, c, d}
    assert fork_delta_devices([], []) == set()


@pytest.mark.parametrize(
    "value", [None, 7, "not-a-uuid", "", ["x"], {"id": "x"}], ids=lambda v: repr(v)[:12]
)
def test_an_end_that_is_not_a_uuid_string_names_no_device(value):
    a = uuid.uuid4()
    entry = {"device_a_id": str(a), "device_b_id": value}
    assert fork_delta_devices([entry], []) == {a}
    assert fork_delta_devices([], [{"port_a": "eth1"}]) == set()


async def test_only_the_reservations_own_devices_are_written_never_a_transit_device():
    """Exactly the reservation's devices that the delta names: not a transit device the
    delta names, and not a device of the reservation the delta does not name."""
    a, b, transit, untouched = (uuid.uuid4() for _ in range(4))
    rid = await _reservation([a, b, untouched], T10, T10 + timedelta(hours=2))
    at = T10 + timedelta(minutes=20)
    written = await _record(rid, released=[_wire(transit, b)], built=[_wire(a, transit)], at=at)
    assert written == sorted([a, b])
    assert await _rows() == sorted([(rid, a, T10, at), (rid, b, T10, at)])


async def test_another_reservation_holding_a_delta_device_is_not_written():
    """Recording is for the saved reservation alone: a non-exclusive device another
    overlapping reservation holds gets no row there."""
    a, shared = uuid.uuid4(), uuid.uuid4()
    mine = await _reservation([a], T10, T10 + timedelta(hours=2))
    await _reservation([shared], T10, T10 + timedelta(hours=2))
    assert await _record(mine, built=[_wire(a, shared)]) == [a]
    assert {r[0] for r in await _rows()} == {mine}


async def test_an_empty_delta_writes_nothing_and_reads_nothing():
    rid = await _reservation([uuid.uuid4()], T10, T10 + timedelta(hours=2))
    statements: list[str] = []

    def record(conn, cursor, statement, *args):
        statements.append(statement)

    sa_event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        assert await _record(rid) == []
        assert await _record(rid, built=[{"port_a": "eth1"}]) == []
    finally:
        sa_event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert [s for s in statements if "SELECT" in s or "INSERT" in s] == []
    assert await _rows() == []


@pytest.mark.parametrize(
    ("status", "ended_at_offset", "at_offset", "counts"),
    [
        (ReservationStatus.ACTIVE, None, timedelta(0), True),
        (ReservationStatus.ACTIVE, None, timedelta(hours=2), False),
        (ReservationStatus.COMPLETED, timedelta(minutes=30), timedelta(minutes=29), True),
        (ReservationStatus.COMPLETED, timedelta(minutes=30), timedelta(minutes=30), False),
        (ReservationStatus.CANCELLED, timedelta(minutes=30), timedelta(minutes=45), False),
        (ReservationStatus.PENDING, None, timedelta(minutes=10), False),
        (ReservationStatus.PENDING_PROVISION, None, timedelta(minutes=10), False),
        (ReservationStatus.FAILED, None, timedelta(minutes=10), False),
    ],
    ids=[
        "active-at-start",
        "active-at-end",
        "released-just-before",
        "released-at-the-instant",
        "cancelled-before-the-save",
        "pending",
        "pending-provision",
        "failed",
    ],
)
async def test_the_save_counts_only_where_the_reservation_counts_activity_then(
    status, ended_at_offset, at_offset, counts
):
    """The same conditions as an event naming the reservation (RES-ACTIVITY-2): a
    status that counts activity and a real window `[start, real_end)` holding the save's
    time. A release that lands while cabling answers the save ends the window first."""
    a = uuid.uuid4()
    ended_at = None if ended_at_offset is None else T10 + ended_at_offset
    rid = await _reservation([a], T10, T10 + timedelta(hours=2), status=status, ended_at=ended_at)
    written = await _record(rid, built=[_wire(a, uuid.uuid4())], at=T10 + at_offset)
    assert written == ([a] if counts else [])
    assert len(await _rows()) == (1 if counts else 0)


async def test_two_saves_in_one_hour_keep_one_row_with_the_earliest_and_latest():
    a = uuid.uuid4()
    rid = await _reservation([a], T10, T10 + timedelta(hours=2))
    middle, early, late = (T10 + timedelta(minutes=m) for m in (30, 5, 55))
    for at, delta in ((middle, "built"), (early, "released"), (late, "built"), (middle, "built")):
        await _record(rid, **{delta: [_wire(a, uuid.uuid4())]}, at=at)
    async with TestSessionLocal() as s:
        (row,) = (await s.execute(select(DeviceActivityHour))).scalars().all()
    assert (row.first_at.replace(tzinfo=UTC), row.last_at.replace(tzinfo=UTC)) == (early, late)


# --- through the real route (functional) ---------------------------------------------


def _client(sub: uuid.UUID, role: str = "user") -> AsyncClient:
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(sub),
        "username": "u",
        "role": role,
    }
    app.dependency_overrides[bearer_scheme] = override_bearer
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _live(devices: list[uuid.UUID]) -> uuid.UUID:
    now = datetime.now(UTC)
    return await _reservation(devices, now - timedelta(hours=1), now + timedelta(hours=2))


def _answer(released=(), built=(), version=4) -> dict:
    return {
        "fork_id": str(uuid.uuid4()),
        "version_number": version,
        "released": list(released),
        "built": list(built),
    }


async def _save(rid, answer, *, status=200, sub=OWNER, role="user", arrived=None):
    async def cabling(*args, **kwargs):
        if arrived is not None:
            arrived.append(datetime.now(UTC))
        return httpx.Response(status, json=answer)

    with patch("app.routers.reservations._cabling_fork_call", new=cabling):
        async with _client(sub, role) as client:
            return await client.post(f"/{rid}/fork/save", json={"canvas_data": {"nodes": []}})


async def _wiring_staged(rid) -> tuple[int, int | None]:
    async with TestSessionLocal() as s:
        events = (await s.execute(select(OutboxEvent))).scalars().all()
        ledger = await s.get(ForkWiringLedger, rid)
    staged = [e for e in events if e.payload.get("event") == "reservation.wiring_changed"]
    return len(staged), None if ledger is None else ledger.last_staged_fork_version


@pytest.mark.parametrize(("sub", "role"), [(OWNER, "user"), (ADMIN, "admin")])
async def test_a_save_records_its_members_at_the_hour_its_answer_arrived(sub, role):
    """The owner's save and an admin's save of someone else's reservation both count
    (issue #1945 open question 2): a person changed the lab through HERD."""
    a, b, transit = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rid = await _live([a, b])
    answer = _answer(released=[_wire(b, transit)], built=[_wire(a, transit)])
    arrived: list[datetime] = []
    resp = await _save(rid, answer, sub=sub, role=role, arrived=arrived)
    after = datetime.now(UTC)
    assert resp.status_code == 200
    assert resp.json() == answer
    rows = await _rows()
    assert [(r[0], r[1]) for r in rows] == sorted([(rid, a), (rid, b)])
    (at,) = {r[3] for r in rows}
    assert arrived[0] <= at <= after
    assert {r[2] for r in rows} == {hour_bucket(at)}
    assert await _wiring_staged(rid) == (1, 4)


class _RouteClock(datetime):
    """Stands in for the route module's `datetime`: `now()` answers `reading`, which the
    test moves as the save proceeds. Set per test, never at import."""

    reading: datetime | None = None

    @classmethod
    def now(cls, tz=None):
        assert cls.reading is not None and tz is UTC
        return cls.reading


async def test_the_save_is_recorded_at_the_clock_read_when_cabling_answers():
    """RES-ACTIVITY-10: the save's time is the clock read taken when cabling's answer
    arrives, not one before the call nor one after the wiring staging. The injected
    clock reads `before` until cabling answers, `arrived` from then until the staging
    starts, and `staged` after; each in a different hour of the reservation's window."""
    from app.routers import reservations as route

    a, transit = uuid.uuid4(), uuid.uuid4()
    before = T10 + timedelta(minutes=5)
    arrived = T10 + timedelta(hours=1, minutes=7)
    staged = T10 + timedelta(hours=2, minutes=13)
    rid = await _reservation([a], T10, T10 + timedelta(hours=4))
    answer = _answer(built=[_wire(a, transit)])
    real_stage = route.stage_wiring_changed

    async def cabling(*args, **kwargs):
        _RouteClock.reading = arrived
        return httpx.Response(200, json=answer)

    async def stage(*args, **kwargs):
        _RouteClock.reading = staged
        return await real_stage(*args, **kwargs)

    _RouteClock.reading = before
    try:
        with (
            patch.object(route, "datetime", _RouteClock),
            patch.object(route, "_cabling_fork_call", new=cabling),
            patch.object(route, "stage_wiring_changed", new=stage),
        ):
            async with _client(OWNER, "user") as client:
                resp = await client.post(f"/{rid}/fork/save", json={"canvas_data": {"nodes": []}})
    finally:
        _RouteClock.reading = None
    assert resp.status_code == 200
    assert await _rows() == [(rid, a, hour_bucket(arrived), arrived)]
    assert await _wiring_staged(rid) == (1, 4)


async def test_a_save_with_an_empty_delta_records_nothing():
    rid = await _live([uuid.uuid4()])
    resp = await _save(rid, _answer())
    assert resp.status_code == 200
    assert await _rows() == []
    assert await _wiring_staged(rid) == (1, 4)


@pytest.mark.parametrize(
    "answer",
    [
        {"version_number": "4", "built": []},
        {"version_number": True, "built": []},
        {"version_number": 4, "built": "not a list"},
        {"version_number": 4, "released": [["not", "an", "object"]]},
        ["a", "list"],
    ],
    ids=["text-version", "bool-version", "built-not-a-list", "entry-not-an-object", "list"],
)
async def test_an_answer_of_the_wrong_shape_records_nothing(answer):
    a = uuid.uuid4()
    rid = await _live([a])
    if isinstance(answer, dict) and answer.get("built") == []:
        answer = {**answer, "built": [_wire(a, uuid.uuid4())]}
    resp = await _save(rid, answer)
    assert resp.status_code == 200
    assert await _rows() == []
    assert await _wiring_staged(rid) == (0, None)


@pytest.mark.parametrize("status", [409, 503])
async def test_a_refused_save_records_nothing(status):
    a = uuid.uuid4()
    rid = await _live([a])
    resp = await _save(rid, {"detail": "refused"}, status=status)
    assert resp.status_code in {409, 503}
    assert await _rows() == []


async def test_a_failed_recording_is_logged_once_by_class_and_the_save_still_answers(caplog):
    """The recording fails after the staging committed: the route answers cabling's
    body with 200, the staging stands, and one ERROR line carries the fixed action,
    the reservation id, and the class name, never the exception's text."""
    a = uuid.uuid4()
    rid = await _live([a])
    answer = _answer(built=[_wire(a, uuid.uuid4())])
    caplog.set_level(logging.DEBUG)
    with patch(
        "app.routers.reservations.record_fork_save_activity",
        new=AsyncMock(side_effect=RuntimeError(MARKER)),
    ):
        resp = await _save(rid, answer)
    assert (resp.status_code, resp.json()) == (200, answer)
    assert await _wiring_staged(rid) == (1, 4)
    assert await _rows() == []
    failed = [
        r for r in caplog.records if getattr(r, "action", None) == FORK_SAVE_ACTIVITY_FAILED_ACTION
    ]
    assert [(r.levelno, r.reservation_id, r.error_class) for r in failed] == [
        (logging.ERROR, str(rid), "RuntimeError")
    ]
    assert failed[0].exc_info is None
    assert MARKER not in caplog.text
    assert all(MARKER not in str(vars(r)) for r in caplog.records)


async def test_a_failed_write_is_rolled_back_and_leaves_no_partial_rows(caplog):
    """The second of two upserts fails: the first is rolled back with it, since the
    recording is one transaction of its own."""
    from app.services import activity_service

    a, b = uuid.uuid4(), uuid.uuid4()
    rid = await _live([a, b])
    real = activity_service._write_hour
    calls = {"n": 0}

    async def second_fails(db, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError(MARKER)
        await real(db, **kwargs)

    with patch.object(activity_service, "_write_hour", new=second_fails):
        resp = await _save(rid, _answer(built=[_wire(a, b)]))
    assert resp.status_code == 200
    assert calls["n"] == 2
    assert await _rows() == []
    assert await _wiring_staged(rid) == (1, 4)


async def test_a_failed_staging_still_records_the_activity(caplog):
    """The other order: the wiring staging fails (logged, healed by the sweep) and the
    recording, in its own transaction after it, still writes."""
    a = uuid.uuid4()
    rid = await _live([a])
    with patch(
        "app.routers.reservations.stage_wiring_changed",
        new=AsyncMock(side_effect=RuntimeError("staging down")),
    ):
        resp = await _save(rid, _answer(built=[_wire(a, uuid.uuid4())]))
    assert resp.status_code == 200
    assert [(r[0], r[1]) for r in await _rows()] == [(rid, a)]
    assert await _wiring_staged(rid) == (0, None)
    assert not [
        r for r in caplog.records if getattr(r, "action", None) == FORK_SAVE_ACTIVITY_FAILED_ACTION
    ]


async def test_a_staging_that_fails_midway_commits_neither_and_the_recording_still_writes():
    """The staging raises after it added its outbox row (the ledger upsert fails): its
    rollback discards that row, so the recording's own commit cannot carry a
    half-staged event with it."""
    from app.services import reservation_service

    a = uuid.uuid4()
    rid = await _live([a])
    with patch.object(
        reservation_service,
        "_upsert_wiring_ledger",
        new=AsyncMock(side_effect=RuntimeError("ledger down")),
    ):
        resp = await _save(rid, _answer(built=[_wire(a, uuid.uuid4())]))
    assert resp.status_code == 200
    assert await _wiring_staged(rid) == (0, None)
    assert [(r[0], r[1]) for r in await _rows()] == [(rid, a)]
