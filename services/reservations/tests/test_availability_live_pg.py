"""Postgres-live proof of the shared window-conflict helper under concurrent bookings (#1939).

test_availability_runs.py and test_availability_routes.py pin the helper and the
routes on SQLite, which has no advisory locks and stores a datetime as text. This file
runs the one recursive query `_holding_windows` on the real `timestamptz` columns and
the real advisory locks:

  - a create that has passed its conflict check and holds its device lock, not yet
    committed, and a second create of an overlapping window started after it: the
    second waits on the lock (seen in `pg_stat_activity`), the availability read made
    meanwhile takes no lock and answers at once from what is committed (free), and
    once the first commits, the second is refused with the first's window in its
    `conflicts`, and the availability read answers the same window busy;
  - N creates of one device over pairwise-overlapping windows, started together:
    exactly one wins, and every loser's `conflicts` names the winner's window and the
    winner's end as `free_at`, equal to the availability answer for its window;
  - runs chain through back-to-back bookings on both sides of the window, through
    the recursive step on Postgres, skipping excluded and terminal reservations;
  - the route answers on a Postgres session with UTC instants.

Gate-ledger scoping follows test_reservation_patch_race_live_pg.py (issue #819):
every test owns random users and random device ids, so no foreign row can match its
queries; it snapshots every other reservation (status and window) before and after,
and deletes its own rows and outbox events in a finally. Rows start 30 hours ahead so
a live sweeper never activates or completes them.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.routers.reservations import bearer_scheme
from app.schemas.reservation import ReservationCreate
from app.services import reservation_service as svc
from app.services.reservation_service import (
    WindowConflict,
    _check_conflicts,
    create_reservation,
    device_holds,
)
from fastapi.security import HTTPAuthorizationCredentials
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

_CONNECT_ARGS = {"server_settings": {"search_path": "reservations"}}


def _make_engine(application_name: str | None = None):
    settings = dict(_CONNECT_ARGS["server_settings"])
    if application_name:
        settings["application_name"] = application_name
    return create_async_engine(PG_DSN, connect_args={"server_settings": settings})


pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


SVC = "app.services.reservation_service"
UTC = timezone.utc
H = timedelta(hours=1)
WAIT_SECONDS = 10.0


@pytest.fixture
async def pg_engine():
    engine = _make_engine()
    await assert_connected_schema(engine, "reservations")
    yield engine
    await engine.dispose()


@pytest.fixture
def session_factory(pg_engine):
    # expire_on_commit=False mirrors herd_common.database.make_database.
    return async_sessionmaker(pg_engine, expire_on_commit=False)


@pytest.fixture
async def scope(session_factory):
    """Random owners and devices; their rows are removed in the finally."""

    class Scope:
        owners = [uuid.uuid4() for _ in range(8)]
        devices = [uuid.uuid4() for _ in range(2)]
        base = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) + 30 * H

        async def my_ids(self):
            async with session_factory() as s:
                return set(
                    (
                        await s.execute(
                            select(Reservation.id).where(Reservation.user_id.in_(self.owners))
                        )
                    )
                    .scalars()
                    .all()
                )

        async def foreign_snapshot(self):
            async with session_factory() as s:
                rows = await s.execute(
                    select(
                        Reservation.id,
                        Reservation.status,
                        Reservation.start_time,
                        Reservation.end_time,
                    ).where(Reservation.user_id.notin_(self.owners))
                )
                return {r.id: (r.status, r.start_time, r.end_time) for r in rows}

        async def insert(self, status, start, end, *, owner=0, devices=None):
            rid = uuid.uuid4()
            async with session_factory() as s:
                s.add(
                    Reservation(
                        id=rid,
                        user_id=self.owners[owner],
                        device_ids=[str(d) for d in (devices or self.devices[:1])],
                        topology_type=TopologyType.PHYSICAL,
                        purpose="live availability",
                        start_time=start,
                        end_time=end,
                        status=status,
                    )
                )
                await s.commit()
            return rid

    sc = Scope()
    before = await sc.foreign_snapshot()
    try:
        yield sc
    finally:
        mine = list(await sc.my_ids())
        async with session_factory() as s:
            if mine:
                await s.execute(
                    text("DELETE FROM reservation_devices WHERE reservation_id = ANY(:ids)"),
                    {"ids": mine},
                )
                await s.execute(
                    text("DELETE FROM outbox WHERE payload->>'reservation_id' = ANY(:ids)"),
                    {"ids": [str(i) for i in mine]},
                )
                await s.execute(
                    text("DELETE FROM reservations WHERE id = ANY(:ids)"), {"ids": mine}
                )
            await s.commit()
        assert await sc.foreign_snapshot() == before


def _inventory(ids, token):
    async def answer():
        return [
            {
                "id": str(d),
                "name": f"live-{str(d)[:6]}",
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "exclusive": True,
            }
            for d in ids
        ]

    return answer()


def _body(device, start, end) -> ReservationCreate:
    return ReservationCreate(device_ids=[device], start_time=start, end_time=end)


async def _wait_for(predicate, what: str):
    """Poll `predicate` until true, failing the test after WAIT_SECONDS."""
    deadline = asyncio.get_running_loop().time() + WAIT_SECONDS
    while not await predicate():
        if asyncio.get_running_loop().time() > deadline:
            pytest.fail(f"timed out waiting for {what}")
        await asyncio.sleep(0.02)


async def test_a_booking_holding_its_lock_is_judged_once_it_commits(scope, session_factory):
    device = scope.devices[0]
    first = (scope.base, scope.base + 2 * H)
    second = (scope.base + H, scope.base + 3 * H)
    tag = uuid.uuid4().hex
    loser_engine = _make_engine(application_name=f"availability-loser-{tag}")
    loser_sessions = async_sessionmaker(loser_engine, expire_on_commit=False)

    real_assert = svc._assert_no_window_conflicts
    holder_checked = asyncio.Event()
    release_holder = asyncio.Event()
    holder_inside = {"value": False}
    calls = {"n": 0}

    async def gated_assert(*args, **kwargs):
        calls["n"] += 1
        await real_assert(*args, **kwargs)
        if calls["n"] == 1:
            holder_inside["value"] = True
            holder_checked.set()
            await asyncio.wait_for(release_holder.wait(), WAIT_SECONDS)
            holder_inside["value"] = False

    async def holder():
        async with session_factory() as s:
            return await create_reservation(s, _body(device, *first), scope.owners[0], "t")

    async def loser():
        async with loser_sessions() as s:
            return await create_reservation(s, _body(device, *second), scope.owners[1], "t")

    async def loser_waits_on_the_lock():
        async with session_factory() as s:
            n = (
                await s.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE application_name = :a "
                        "AND wait_event_type = 'Lock' AND wait_event = 'advisory'"
                    ),
                    {"a": f"availability-loser-{tag}"},
                )
            ).scalar_one()
            return n == 1

    try:
        with (
            patch(f"{SVC}._fetch_devices", new=_inventory),
            patch(f"{SVC}._assert_no_window_conflicts", new=gated_assert),
        ):
            holder_task = asyncio.create_task(holder())
            await asyncio.wait_for(holder_checked.wait(), WAIT_SECONDS)
            loser_task = asyncio.create_task(loser())
            await _wait_for(loser_waits_on_the_lock, "the second create to wait on the lock")

            # The availability read takes no lock: it answers while both creates are in
            # flight, from what is committed, which is nothing yet.
            async with session_factory() as s:
                during = await asyncio.wait_for(
                    device_holds(s, [device], *second, exclusive_device_ids=None),
                    WAIT_SECONDS,
                )
            assert during[0].free is True
            assert holder_inside["value"] is True
            assert not loser_task.done()

            release_holder.set()
            won = await asyncio.wait_for(holder_task, WAIT_SECONDS)
            with pytest.raises(WindowConflict) as refused:
                await asyncio.wait_for(loser_task, WAIT_SECONDS)
    finally:
        release_holder.set()
        await loser_engine.dispose()

    assert won.status == ReservationStatus.PENDING
    [conflict] = refused.value.conflicts
    assert (conflict.device_id, conflict.free_at) == (device, first[1])
    assert [(r.start_time, r.end_time, r.reservation_ids) for r in conflict.busy] == [
        (first[0], first[1], (won.id,))
    ]
    assert str(refused.value) == (
        f"Time conflict: devices ['{device}'] already reserved in the requested window"
    )
    async with session_factory() as s:
        after = await device_holds(s, [device], *second, exclusive_device_ids=None)
    assert after == refused.value.conflicts


async def test_concurrent_creates_have_one_winner_and_every_loser_names_its_window(
    scope, session_factory
):
    device = scope.devices[0]
    # Every window contains [base + 4h, base + 5h), so every pair overlaps.
    windows = [(scope.base + i * H, scope.base + (5 + i) * H) for i in range(5)]
    gate = asyncio.Event()

    async def book(i):
        await gate.wait()
        async with session_factory() as s:
            try:
                return await create_reservation(s, _body(device, *windows[i]), scope.owners[i], "t")
            except WindowConflict as exc:
                return exc

    with patch(f"{SVC}._fetch_devices", new=_inventory):
        tasks = [asyncio.create_task(book(i)) for i in range(len(windows))]
        gate.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks), 4 * WAIT_SECONDS)

    winners = [(i, r) for i, r in enumerate(results) if isinstance(r, Reservation)]
    assert len(winners) == 1, results
    [(w, won)] = winners
    for i, result in enumerate(results):
        if i == w:
            continue
        assert isinstance(result, WindowConflict), result
        [conflict] = result.conflicts
        assert conflict.free_at == windows[w][1]
        assert [(r.start_time, r.end_time) for r in conflict.busy] == [windows[w]]
        async with session_factory() as s:
            answer = await device_holds(s, [device], *windows[i], exclusive_device_ids=None)
            named = await _check_conflicts(s, [device], *windows[i])
        assert answer == result.conflicts
        assert named == [device]


async def test_runs_chain_through_back_to_back_bookings_on_postgres(scope, session_factory):
    b = scope.base
    device, neighbour = scope.devices
    before_1 = await scope.insert(ReservationStatus.ACTIVE, b - 3 * H, b - H)
    before_2 = await scope.insert(ReservationStatus.PENDING, b - H, b + H)
    after_1 = await scope.insert(ReservationStatus.PENDING_PROVISION, b + H, b + 4 * H)
    excluded = await scope.insert(ReservationStatus.PENDING, b + 4 * H, b + 5 * H)
    await scope.insert(ReservationStatus.CANCELLED, b + 4 * H, b + 6 * H)
    await scope.insert(ReservationStatus.COMPLETED, b - 6 * H, b - 3 * H)
    beyond_gap = await scope.insert(ReservationStatus.PENDING, b + 5 * H, b + 6 * H)
    await scope.insert(ReservationStatus.PENDING, b, b + 9 * H, devices=[neighbour])

    async with session_factory() as s:
        holds = await device_holds(
            s,
            [device, neighbour],
            b,
            b + 30 * timedelta(minutes=1),
            exclusive_device_ids={str(device)},
            exclude_id=excluded,
        )
        kept = await device_holds(
            s, [device], b, b + 30 * timedelta(minutes=1), exclusive_device_ids=None
        )
    [mine, shared] = holds
    assert [(r.start_time, r.end_time, r.reservation_ids) for r in mine.busy] == [
        (b - 3 * H, b + 4 * H, (before_1, before_2, after_1))
    ]
    assert mine.free_at == b + 4 * H
    assert (shared.exclusive, shared.free) == (False, True)
    # Without the exclusion the chain runs on through the excluded booking.
    assert kept[0].free_at == b + 6 * H
    assert kept[0].busy[0].reservation_ids == (before_1, before_2, after_1, excluded, beyond_gap)


async def test_the_route_answers_on_a_postgres_session(scope, session_factory):
    b = scope.base
    device = scope.devices[0]
    rid = await scope.insert(ReservationStatus.PENDING, b + H, b + 2 * H)

    async def pg_db():
        async with session_factory() as s:
            yield s

    app.dependency_overrides[get_db] = pg_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(scope.owners[7]),
        "username": "admin",
        "role": "admin",
    }
    app.dependency_overrides[bearer_scheme] = lambda: HTTPAuthorizationCredentials(
        scheme="Bearer", credentials="t"
    )
    try:
        with patch(f"{SVC}._fetch_devices", new=AsyncMock(side_effect=RuntimeError("down"))):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                resp = await c.post(
                    "/availability",
                    json={
                        "device_ids": [str(device)],
                        "start_time": (b + 90 * timedelta(minutes=1)).isoformat(),
                        "end_time": (b + 3 * H).astimezone(timezone(-5 * H)).isoformat(),
                    },
                )
    finally:
        app.dependency_overrides.clear()

    def z(dt):
        return dt.isoformat().replace("+00:00", "Z")

    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "start_time": z(b + 90 * timedelta(minutes=1)),
        "end_time": z(b + 3 * H),
        "devices": [
            {
                "device_id": str(device),
                "exclusive": True,
                "free": False,
                "free_at": z(b + 2 * H),
                "busy": [
                    {
                        "start_time": z(b + H),
                        "end_time": z(b + 2 * H),
                        "reservation_ids": [str(rid)],
                    }
                ],
            }
        ],
    }
