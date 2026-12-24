"""Postgres-live proof of the stored device names (issue #2150, RES-CREATE-24, RES-SWEEP-12).

test_kept_device_names.py pins the rules on SQLite, which orders and compares a UUID as
text, checks no column width, and shares one connection between sessions. On the real
columns, through the production code over its own sessions:

  - the sweep's batches walk the memberships by (reservation_id, device_id) in the
    `uuid` order Postgres compares by, so every nameless membership is asked for once,
    each instance device among them is named, and the pass ends;
  - a device edit leaves a kept device's row as it was (its name and its `added_at`),
    answers both devices' join times, deletes the departed one, and stores a name as wide as the column in a multi-byte
    script.

Runs on the gate's used ledger (issue #819): the sweep reads every live reservation, so
inventory is a stub that calls only this suite's devices instances, and every membership of
another reservation is compared before and after. Own rows, under a random user, are deleted
in a finally.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.models.reservation import (
    DEVICE_NAME_MAX_LENGTH,
    Reservation,
    ReservationDevice,
    ReservationDynamicRequest,
    ReservationStatus,
    TopologyType,
)
from app.schemas.reservation import ReservationResponse, ReservationUpdate
from app.services import reservation_service as svc
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def sessions():
    engine = create_async_engine(
        PG_DSN, connect_args={"server_settings": {"search_path": "reservations"}}
    )
    await assert_connected_schema(engine, "reservations")
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _memberships(sessions, owner: uuid.UUID, *, mine: bool) -> dict:
    column = Reservation.user_id
    async with sessions() as db:
        rows = await db.execute(
            select(
                ReservationDevice.reservation_id,
                ReservationDevice.device_id,
                ReservationDevice.device_name,
                ReservationDevice.added_at,
            )
            .join(Reservation, Reservation.id == ReservationDevice.reservation_id)
            .where(column == owner if mine else column != owner)
        )
        return {(r[0], r[1]): (r[2], r[3]) for r in rows}


@pytest.fixture
async def owner(sessions):
    user_id = uuid.uuid4()
    foreign = await _memberships(sessions, user_id, mine=False)
    try:
        yield user_id
        assert await _memberships(sessions, user_id, mine=False) == foreign
    finally:
        async with sessions() as db:
            await db.execute(
                text(
                    "DELETE FROM outbox WHERE payload->>'reservation_id' IN "
                    "(SELECT id::text FROM reservations WHERE user_id = :u)"
                ),
                {"u": user_id},
            )
            await db.execute(text("DELETE FROM reservations WHERE user_id = :u"), {"u": user_id})
            await db.commit()


async def _book(sessions, owner, names: dict[uuid.UUID, str | None]) -> uuid.UUID:
    now = datetime.now(timezone.utc)
    row = Reservation(
        id=uuid.uuid4(),
        user_id=owner,
        owner_name="kept-names-live",
        topology_type=TopologyType.PHYSICAL,
        start_time=now - timedelta(minutes=5),
        end_time=now + timedelta(hours=1),
        status=ReservationStatus.ACTIVE,
    )
    row.add_devices(names, {d: n for d, n in names.items() if n is not None})
    row.dynamic_requests = [ReservationDynamicRequest(template_id=uuid.uuid4())]
    async with sessions() as db:
        db.add(row)
        await db.commit()
    return row.id


async def test_the_sweep_reaches_every_nameless_instance_device_once(sessions, owner, monkeypatch):
    monkeypatch.setattr(svc, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(svc, "DEVICE_NAME_FILL_BATCH", 3)
    # High and low first bytes, so an order by signed bytes would lose some.
    devices = [uuid.UUID(bytes=bytes([b]) + uuid.uuid4().bytes[1:]) for b in (0, 127, 128, 255)]
    booked = [await _book(sessions, owner, dict.fromkeys(devices)) for _ in range(3)]
    asked: list[uuid.UUID] = []

    async def read(device_ids):
        asked.extend(device_ids)
        return [
            {"name": f"vm-{d}", "request_id": str(uuid.uuid4())}
            if d in devices
            else RuntimeError("another reservation's device")
            for d in device_ids
        ]

    monkeypatch.setattr(svc, "_fetch_devices_best_effort", read)
    after = await svc.name_live_instance_devices(None)
    while after is not None:
        after = await svc.name_live_instance_devices(after)

    mine = await _memberships(sessions, owner, mine=True)
    assert {key: name for key, (name, _) in mine.items()} == {
        (rid, d): f"vm-{d}" for rid in booked for d in devices
    }
    # One pass: a device is asked at most once per reservation that holds it.
    assert all(1 <= asked.count(d) <= len(booked) for d in devices)


async def test_an_edit_keeps_a_kept_devices_row_and_stores_the_widest_name(sessions, owner):
    kept, gone, added = (uuid.uuid4() for _ in range(3))
    rid = await _book(sessions, owner, {kept: "fw-01", gone: "sw-01"})
    before = await _memberships(sessions, owner, mine=True)
    widest = "\u7db2" * DEVICE_NAME_MAX_LENGTH
    records = [
        {
            "id": str(device_id),
            "name": name,
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "exclusive": False,
        }
        for device_id, name in ((kept, "renamed"), (added, widest))
    ]
    with (
        patch.object(svc, "_fetch_devices", new=AsyncMock(return_value=records)),
        patch.object(svc, "_release_exclusive_devices_best_effort", new=AsyncMock()),
        patch.object(svc, "_prune_removed_devices_from_fork_best_effort", new=AsyncMock()),
    ):
        async with sessions() as db:
            answer = ReservationResponse.model_validate(
                await svc.update_reservation(
                    db, rid, owner, ReservationUpdate(device_ids=[kept, added]), token="t"
                )
            )

    after = await _memberships(sessions, owner, mine=True)
    assert set(after) == {(rid, kept), (rid, added)}
    assert after[(rid, kept)] == before[(rid, kept)]
    assert after[(rid, added)][0] == widest
    # The edit's own answer has each join time, the added device's the later (RES-VIEW-11).
    assert answer.device_added_at == {d: at for (_rid, d), (_name, at) in after.items()}
    assert answer.device_added_at[added] > answer.device_added_at[kept]
