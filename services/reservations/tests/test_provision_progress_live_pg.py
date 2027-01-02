"""Postgres-live proof of the provision timeout's races (issue #2584, RES-SWEEP-6,
RES-PROGRESS-1 to RES-PROGRESS-3).

test_provision_progress.py pins what each step decides, on SQLite, which never contends
for a row. Here the sweep's own step (`_fail_timed_out_provisions`), the writer of signs
(`handle_progress_event`) and execution's callback (`apply_provision_result`) run as
concurrent tasks over separate PostgreSQL sessions:

- a sign that arrives as the sweep judges the row, 1,000 rounds: the reservation is failed
  with one `reservation.failed`, or it goes on with the sign recorded and none, never both
  and never neither; `reservation.failed` is what has execution destroy the instances, so
  none is left without a reservation;
- both orders of the same two, with the first held open before its commit;
- the sweep beside the successful callback and a sign, 200 rounds;
- many signs at once over the same waiting rows, from two consumers: none waits for a row
  another holds, so none is refused by a deadlock.

Every test runs in a scratch schema of its own (issue #2245). It seeds no strangers' rows:
the sweep's select and a sign of other work act on every waiting reservation there is.
Env contract: herd_common.pg_live_suite.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.models.outbox import OutboxEvent
from app.models.reservation import Reservation, ReservationStatus
from app.services import provision_progress, reservation_service
from app.tasks.expiration import _fail_timed_out_provisions
from herd_common.pg_live_suite import (
    assert_connected_schema,
    pg_live_target,
    scratch_schema,
)
from herd_common.provision_progress import ProvisionStage, build_provision_progress
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._waiting_rows import read, waiting_row

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


ALWAYS = provision_progress.HEARD_ALWAYS
PENDING_PROVISION = ReservationStatus.PENDING_PROVISION
FAILED = ReservationStatus.FAILED
ACTIVE = ReservationStatus.ACTIVE
S = ProvisionStage


@pytest.fixture
async def sessions():
    async with scratch_schema(PG_DSN, Base.metadata, "provision_progress") as schema:
        engine = create_async_engine(
            PG_DSN, connect_args={"server_settings": {"search_path": schema}}
        )
        try:
            await assert_connected_schema(engine, schema)
            yield async_sessionmaker(engine, expire_on_commit=False)
        finally:
            await engine.dispose()


def _now():
    return datetime.now(timezone.utc)


async def _store(sessions, *rows):
    async with sessions() as db:
        db.add_all(rows)
        await db.commit()
    return [row.id for row in rows]


def _event(rid, stage=S.MAKING, made=1):
    return build_provision_progress(
        reservation_id=rid,
        stage=None if rid is None else stage,
        made=None if rid is None else made,
        occurred_at=_now(),
    )


async def _sweep(sessions, *, before_commit=None):
    async with sessions() as db:
        failed = await _fail_timed_out_provisions(db, _now(), ALWAYS)
        ids = [row.id for row in failed]
        if before_commit is not None:
            await before_commit()
        await db.commit()
    return ids


async def _events(sessions, subject="herd.reservations.failed"):
    async with sessions() as db:
        rows = (await db.scalars(select(OutboxEvent).where(OutboxEvent.subject == subject))).all()
    return [uuid.UUID(row.payload["reservation_id"]) for row in rows]


async def _race(*parties):
    """Run the parties from one starting line."""
    line = asyncio.Event()

    async def run(party, delay):
        await line.wait()
        await asyncio.sleep(delay)
        return await party()

    tasks = [asyncio.create_task(run(party, delay)) for party, delay in parties]
    await asyncio.sleep(0)
    line.set()
    return await asyncio.gather(*tasks)


async def test_a_sign_beside_the_sweep_is_one_or_the_other_in_every_round(sessions):
    """Half the rounds with a sign that names the reservation, half with one of other
    work; offsets of up to 3 ms either way, so each side wins some."""
    outcomes = {"failed": 0, "goes on": 0}
    for round_ in range(1000):
        (rid,) = await _store(sessions, waiting_row(_now(), waited=5_000, wanted=2))
        named = rid if round_ % 2 else None
        ahead = (round_ % 13 - 6) / 2000
        before = _now()
        swept, _ = await _race(
            (lambda: _sweep(sessions), max(ahead, 0)),
            (
                lambda named=named: provision_progress.handle_progress_event(
                    _event(named), sessions
                ),
                max(-ahead, 0),
            ),
        )
        row = await read(sessions, rid)
        if row.status == FAILED:
            assert swept == [rid]
            assert row.provision_failure == "not_started"
            assert row.provision_progress_at is None and row.provision_stage is None
            outcomes["failed"] += 1
        else:
            assert row.status == PENDING_PROVISION and swept == []
            assert row.provision_failure is None and row.ended_at is None
            assert row.provision_progress_at is None or row.provision_progress_at >= before
            # A sign of other work skips a row the sweep is writing; the sweep then fails
            # it. A row that goes on was heard of.
            assert row.provision_progress_at is not None
            outcomes["goes on"] += 1
        assert (await _events(sessions)).count(rid) == (1 if row.status == FAILED else 0)
        async with sessions() as db:
            await db.execute(
                update(type(row))
                .where(type(row).id == rid)
                .values(status=ReservationStatus.CANCELLED)
            )
            await db.commit()
    assert min(outcomes.values()) >= 50, outcomes


@pytest.mark.parametrize("named", [True, False])
async def test_the_sweep_first_leaves_the_sign_nothing_to_write(sessions, named):
    (rid,) = await _store(sessions, waiting_row(_now(), waited=5_000))
    signs = []

    async def sign_arrives():
        signs.append(
            asyncio.create_task(
                provision_progress.handle_progress_event(_event(rid if named else None), sessions)
            )
        )
        # A sign that names the row waits for it; one of other work passes it by.
        done, _ = await asyncio.wait(signs, timeout=0.3)
        assert bool(done) is not named

    assert await _sweep(sessions, before_commit=sign_arrives) == [rid]
    await asyncio.gather(*signs)
    row = await read(sessions, rid)
    assert (row.status, row.provision_stage, row.provision_progress_at) == (FAILED, None, None)


@pytest.mark.parametrize("named", [True, False])
async def test_a_sign_first_keeps_the_row_from_a_sweep_that_already_chose_it(sessions, named):
    (rid,) = await _store(sessions, waiting_row(_now(), waited=5_000))
    sign = provision_progress.parse_provision_progress(_event(rid if named else None))
    async with sessions() as db:
        await provision_progress.record_progress(db, sign, _now())
        sweep = asyncio.create_task(_sweep(sessions))
        # Its select reads the row as it was; its claim waits for this transaction.
        done, _ = await asyncio.wait([sweep], timeout=0.3)
        assert not done
        await db.commit()
    assert await sweep == []
    assert (await read(sessions, rid)).status == PENDING_PROVISION
    assert await _events(sessions) == []


async def test_the_sweep_the_callback_and_a_sign_leave_one_end(sessions):
    ends = {FAILED: 0, ACTIVE: 0}

    async def callback(rid):
        async with sessions() as db:
            _, applied = await reservation_service.apply_provision_result(
                db, rid, succeeded=True, device_ids=[]
            )
        return applied

    quiet = {
        name: AsyncMock()
        for name in ("_make_fork_of_started_booking", "_report_overlaps_after_exclusive_flip")
    }
    with patch.multiple(reservation_service, **quiet):
        for round_ in range(200):
            (rid,) = await _store(sessions, waiting_row(_now(), waited=5_000))
            swept, applied, _ = await _race(
                (lambda: _sweep(sessions), (round_ % 5) / 1000),
                (lambda rid=rid: callback(rid), (round_ % 7) / 1000),
                (
                    lambda rid=rid: provision_progress.handle_progress_event(
                        _event(rid, S.FINISHED), sessions
                    ),
                    (round_ % 3) / 1000,
                ),
            )
            row = await read(sessions, rid)
            assert row.status in ends
            assert (swept == [rid], applied) == (row.status == FAILED, row.status == ACTIVE)
            failed = (await _events(sessions)).count(rid)
            created = (await _events(sessions, "herd.reservations.created")).count(rid)
            assert (failed, created) == ((1, 0) if row.status == FAILED else (0, 1))
            ends[row.status] += 1
    assert all(ends.values()), ends


async def test_signs_from_two_consumers_over_the_same_rows_never_deadlock(sessions):
    rows = await _store(sessions, *(waiting_row(_now(), waited=100) for _ in range(40)))

    async def consumer(offset):
        for i in range(100):
            await provision_progress.handle_progress_event(
                _event(rows[(offset + i * 7) % len(rows)], made=0), sessions
            )

    await asyncio.gather(*(consumer(offset) for offset in (0, 3, 11, 20)))
    for rid in rows:
        row = await read(sessions, rid)
        assert (row.provision_stage, row.status) == ("making", PENDING_PROVISION)


async def test_a_sign_while_a_person_edits_the_row_does_not_wait(sessions):
    """Another writer holds one waiting row: a sign of other work passes it by and reaches
    the rest."""
    held, free = await _store(
        sessions, waiting_row(_now(), waited=100), waiting_row(_now(), waited=100)
    )
    async with sessions() as db:
        await db.execute(update(Reservation).where(Reservation.id == held).values(purpose="edited"))
        async with asyncio.timeout(10):
            await provision_progress.handle_progress_event(_event(None), sessions)
        await db.commit()
    assert (await read(sessions, held)).provision_progress_at is None
    assert (await read(sessions, free)).provision_progress_at > _now() - timedelta(minutes=1)
