"""Postgres-live proof that the wiring-refusal write takes turns with its racers.

Rules RES-FORK-21, RES-FORK-23, and RES-FORK-25. `_record_wiring_refusal` reads the
stored refusal under a row lock (`SELECT ... FOR UPDATE`), writes only while the
reservation is ACTIVE, stages `reservation.wiring_refused` when the stored reason
changes, and stages `reservation.wiring_unblocked` when it clears a refusal. SQLite,
which the unit suites use, takes no row locks, so only a real Postgres can pin the
races. Each runs as REAL concurrent asyncio tasks over SEPARATE sessions, through the
production function:

  - a status compare-and-swap holds the row (ACTIVE to COMPLETED, not committed): the
    record waits on it, then finds the row ended and writes nothing, stages nothing;
    a clear racing a cancel waits the same way and leaves the ended row alone;
  - two writers of the same refusal, both held behind a third transaction's lock:
    they write one after the other, the second reads what the first committed, and
    the owner is told once;
  - two clears of one refusal (the sweep and a lazy create on read), held the same
    way: one clears it and tells the owner, the other finds nothing to clear.

The row lock and the ACTIVE condition on the UPDATE each close the first race on
their own, so only removing both makes the first test fail; removing the row lock
alone makes the second fail. The clear's locked read and its UPDATE's conditions each
close the third race on their own as well.

Env contract identical to test_reservation_status_cas_live_pg.py (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). Every test runs in a scratch schema of its own that already
holds strangers' reservations (`tests/_scratch_ledger.py`, issues #2245 and #819), so no
sweep or relay of a running stack selects its rows or events; every reservation of
another owner is snapshotted before and after and must be unchanged.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from app.models.outbox import OutboxEvent
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.services import reservation_service
from app.services.reservation_service import _claim_status_transition, _record_wiring_refusal
from herd_common.pg_live_suite import pg_live_target
from sqlalchemy import select, text

from tests._scratch_ledger import scratch_ledger

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


ACTIVE = ReservationStatus.ACTIVE
SUBJECT = "herd.reservations.wiring_refused"
UNBLOCKED_SUBJECT = "herd.reservations.wiring_unblocked"
# How long a blocked task is given to prove it is blocked.
BLOCK_SECONDS = 0.5
RECORD = {
    "reason": "port_claimed",
    "ports": [{"device_id": str(uuid.uuid4()), "port": "eth1"}],
    "ports_omitted": 0,
}


@pytest.fixture
async def ledger():
    async with scratch_ledger(PG_DSN, "wiring_refusal") as made:
        yield made


@pytest.fixture
def session_factory(ledger):
    with patch.object(reservation_service, "AsyncSessionLocal", ledger.sessions):
        yield ledger.sessions


@pytest.fixture
async def scope(session_factory):
    """A random owner; foreign rows snapshotted."""

    class Scope:
        user_id = uuid.uuid4()

        async def foreign_snapshot(self):
            async with session_factory() as s:
                rows = await s.execute(
                    select(
                        Reservation.id,
                        Reservation.status,
                        Reservation.wiring_refused_at,
                    ).where(Reservation.user_id != self.user_id)
                )
                return {r.id: (r.status, r.wiring_refused_at) for r in rows}

        async def told(self, rid, subject=SUBJECT):
            async with session_factory() as s:
                rows = (
                    (
                        await s.execute(
                            select(OutboxEvent).where(
                                OutboxEvent.subject == subject,
                                text("payload->>'reservation_id' = :rid").bindparams(rid=str(rid)),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            return [r.payload for r in rows]

    sc = Scope()
    yield sc, await sc.foreign_snapshot()


async def _insert_active(session_factory, sc, record: dict | None = None) -> uuid.UUID:
    rid = uuid.uuid4()
    now = datetime.now(timezone.utc)
    async with session_factory() as s:
        s.add(
            Reservation(
                id=rid,
                user_id=sc.user_id,
                device_ids=[str(uuid.uuid4())],
                topology_type=TopologyType.PHYSICAL,
                purpose="live pg wiring refusal",
                start_time=now - timedelta(hours=1),
                end_time=now + timedelta(hours=1),
                status=ACTIVE,
                wiring_refusal_record=record,
                wiring_refused_at=now if record is not None else None,
            )
        )
        await s.commit()
    return rid


async def _row(session_factory, rid):
    async with session_factory() as s:
        return (
            await s.execute(
                select(
                    Reservation.status,
                    Reservation.wiring_refusal_record,
                    Reservation.wiring_refusal_record.is_(None).label("record_is_null"),
                ).where(Reservation.id == rid)
            )
        ).one()


@pytest.mark.parametrize(
    ("new_status", "stored", "write", "outcome"),
    [
        (ReservationStatus.COMPLETED, None, RECORD, "not_active"),
        (ReservationStatus.CANCELLED, RECORD, None, "unchanged"),
    ],
    ids=["record-racing-a-release", "clear-racing-a-cancel"],
)
async def test_a_write_racing_a_status_change_waits_and_leaves_the_ended_row_alone(
    session_factory, scope, new_status, stored, write, outcome
):
    sc, foreign_before = scope
    rid = await _insert_active(session_factory, sc, stored)

    async with session_factory() as cas:
        assert await _claim_status_transition(
            cas, rid, {ACTIVE}, new_status, ended_at=datetime.now(timezone.utc)
        )
        # The compare-and-swap holds the row lock until it commits.
        writer = asyncio.create_task(_record_wiring_refusal(rid, write))
        await asyncio.sleep(BLOCK_SECONDS)
        assert not writer.done(), "the refusal write did not wait on the status change"
        await cas.commit()
    assert await writer == outcome

    row = await _row(session_factory, rid)
    assert row.status == new_status
    if stored is None:
        assert row.record_is_null
    else:
        assert row.wiring_refusal_record == stored
    assert await sc.told(rid) == []
    assert await sc.told(rid, UNBLOCKED_SUBJECT) == []
    assert await sc.foreign_snapshot() == foreign_before


async def test_two_writers_of_one_refusal_take_turns_and_tell_the_owner_once(
    session_factory, scope
):
    sc, foreign_before = scope
    rid = await _insert_active(session_factory, sc)

    async with session_factory() as holder:
        # A third transaction holds the row, so both writers start before either reads.
        await holder.execute(select(Reservation.id).where(Reservation.id == rid).with_for_update())
        first = asyncio.create_task(_record_wiring_refusal(rid, RECORD))
        second = asyncio.create_task(_record_wiring_refusal(rid, RECORD))
        await asyncio.sleep(BLOCK_SECONDS)
        assert not first.done() and not second.done()
        await holder.commit()
    outcomes = sorted(await asyncio.gather(first, second))

    assert outcomes == ["unchanged", "written"]
    assert (await _row(session_factory, rid)).wiring_refusal_record == RECORD
    told = await sc.told(rid)
    assert [(e["reason"], e["user_id"]) for e in told] == [("port_claimed", str(sc.user_id))]
    assert await sc.foreign_snapshot() == foreign_before


async def test_two_clears_of_one_refusal_take_turns_and_tell_the_owner_once(session_factory, scope):
    sc, foreign_before = scope
    rid = await _insert_active(session_factory, sc, RECORD)

    async with session_factory() as holder:
        # A third transaction holds the row, so both clears start before either reads.
        await holder.execute(select(Reservation.id).where(Reservation.id == rid).with_for_update())
        first = asyncio.create_task(_record_wiring_refusal(rid, None))
        second = asyncio.create_task(_record_wiring_refusal(rid, None))
        await asyncio.sleep(BLOCK_SECONDS)
        assert not first.done() and not second.done()
        await holder.commit()
    outcomes = sorted(await asyncio.gather(first, second))

    assert outcomes == ["unchanged", "written"]
    assert (await _row(session_factory, rid)).record_is_null
    told = await sc.told(rid, UNBLOCKED_SUBJECT)
    assert [(e["event"], e["user_id"]) for e in told] == [
        ("reservation.wiring_unblocked", str(sc.user_id))
    ]
    assert await sc.told(rid) == []
    assert await sc.foreign_snapshot() == foreign_before
