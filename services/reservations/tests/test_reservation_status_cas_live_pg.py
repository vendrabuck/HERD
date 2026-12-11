"""Postgres-live proof that reservation status transitions are compare-and-swaps.

Issue #899. `create_reservation` (immediate, physical-only path) committed
PENDING_PROVISION, spent seconds on inventory HTTP calls, then wrote ACTIVE with an
UPDATE keyed by id alone. A cancel that committed in that window was overwritten,
leaving a zombie ACTIVE reservation with both a terminal and a created event. The
auto-complete sweep versus a manual release had the same shape with a smaller window
and staged two terminal events. Every transition is now a conditional
`UPDATE ... WHERE id = :id AND status IN (:expected)` whose rowcount decides who
performs the side effects.

The SQLite unit suites (test_reservation_status_cas.py, test_expiration_status_cas.py)
pin each loser path deterministically, but SQLite never contends for a row. This file
runs the two races as REAL concurrent asyncio tasks over SEPARATE Postgres sessions,
through the real production functions and the real ORM models:

  - create_reservation versus cancel_reservation: the create's inventory flip is a
    slow stub, the cancel fires from a second session mid-flip (deterministic), and a
    jittered loop fires it at offsets straddling the flip's end so the row lock
    itself is contended;
  - the sweep's auto-complete step (`_complete_expired_rows`) versus
    release_reservation on the same ACTIVE row;
  - the real end (issue #1938, RES-STATUS-4): release versus the sweep's auto-complete
    and cancel versus release, each in both orders. A third connection holds the row
    `FOR UPDATE`; the first party starts and is seen waiting on a lock in
    pg_stat_activity (by its own `application_name`), then the second, then the holder
    commits. Postgres queues row-lock waiters on the tuple lock in arrival order, so
    the first party wins; the stored `ended_at` is its clock (each party has a
    distinct one) and never the loser's;
  - the utilization report on the real `timestamptz` column: an `ended_at` written at
    a non-UTC offset is counted as its instant (OPS-REPORT-2), which SQLite, keeping no
    offset, cannot show.

Asserted in every race: the row ends in exactly one terminal status, exactly one
terminal event is staged for it, a lost create stages no reservation.created and
makes no fork call, and no zombie ACTIVE survives a cancel that returned CANCELLED.

Env contract identical to services/cabling/tests/test_fork_restore_save_race_live_pg.py:
    HERD_TEST_PG_DSN        SQLAlchemy asyncpg DSN of the database to use. Unset or
                            empty, the suite is skipped and connects to nothing; a
                            named database that does not answer skips it too.
    HERD_TEST_PG_REQUIRED   "1" (or any value not in ("", "0")) turns either skip
                            into an error at setup (herd_common.pg_live_suite).

Gate-ledger scoping (issue #819). The gate runs this suite against its ALREADY-USED
database, so every test scopes to the reservations it created (a random user_id and
random device ids; nothing else references them), snapshots every OTHER reservation
row before and after and asserts nothing about them changed, and deletes its own rows
and outbox events in a finally. The sweep's whole-table select is deliberately NOT
run: `_complete_expired_rows` is called with this test's own row only. Rows are given
an end_time an hour ahead so a live reservations service's sweeper (the gate stack
runs one every few seconds) never touches them; the auto-complete step does not look
at the clock, it completes whatever rows it is handed.

The engine pins search_path to the reservations schema: the models are mapped
schema-less by the SQLite-oriented conftest, and `outbox` exists in several service
schemas, so the database-level search_path would be ambiguous.
"""

from __future__ import annotations

import asyncio
import contextvars
import random
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.models.outbox import OutboxEvent
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.schemas.reservation import ReservationCreate
from app.services.reporting_service import build_utilization_report
from app.services.reservation_service import (
    cancel_reservation,
    create_reservation,
    release_reservation,
)
from app.tasks.expiration import _complete_expired_rows
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

_CONNECT_ARGS = {"server_settings": {"search_path": "reservations"}}


def _make_engine():
    return create_async_engine(PG_DSN, connect_args=_CONNECT_ARGS)


pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


SVC = "app.services.reservation_service"
PENDING_PROVISION = ReservationStatus.PENDING_PROVISION
ACTIVE = ReservationStatus.ACTIVE
CANCELLED = ReservationStatus.CANCELLED
COMPLETED = ReservationStatus.COMPLETED

# Long enough that a task started mid-flip provably lands inside it, short enough to
# keep the suite quick.
FLIP_SECONDS = 0.4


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
    """Per-test ownership: a random user and device set, cleaned up in the finally.

    Yields an object carrying the ids, a `foreign_snapshot()` for the untouched-rows
    assertion, and `events()` scoped to this test's reservations.
    """

    class Scope:
        user_id = uuid.uuid4()
        device_ids = [uuid.uuid4(), uuid.uuid4()]
        started = datetime.now(timezone.utc)

        async def my_ids(self):
            async with session_factory() as s:
                return set(
                    (
                        await s.execute(
                            select(Reservation.id).where(Reservation.user_id == self.user_id)
                        )
                    )
                    .scalars()
                    .all()
                )

        async def foreign_snapshot(self):
            async with session_factory() as s:
                rows = await s.execute(
                    select(Reservation.id, Reservation.status).where(
                        Reservation.user_id != self.user_id
                    )
                )
                return {r.id: r.status for r in rows}

        async def events(self, subject=None):
            mine = {str(i) for i in await self.my_ids()}
            async with session_factory() as s:
                stmt = select(OutboxEvent).where(OutboxEvent.created_at >= self.started)
                if subject:
                    stmt = stmt.where(OutboxEvent.subject == subject)
                rows = (await s.execute(stmt)).scalars().all()
            return [r for r in rows if r.payload.get("reservation_id") in mine]

    sc = Scope()
    before = await sc.foreign_snapshot()
    try:
        yield sc, before
    finally:
        mine = [str(i) for i in await sc.my_ids()]
        async with session_factory() as s:
            if mine:
                await s.execute(
                    text("DELETE FROM reservation_devices WHERE reservation_id = ANY(:ids)"),
                    {"ids": [uuid.UUID(i) for i in mine]},
                )
                await s.execute(
                    text("DELETE FROM outbox WHERE payload->>'reservation_id' = ANY(:ids)"),
                    {"ids": mine},
                )
                await s.execute(
                    text("DELETE FROM reservations WHERE id = ANY(:ids)"),
                    {"ids": [uuid.UUID(i) for i in mine]},
                )
            await s.commit()


def _devices(ids):
    return [
        {
            "id": str(i),
            "name": f"live-{str(i)[:6]}",
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "exclusive": True,
        }
        for i in ids
    ]


async def _exclusive(ids):
    return [{"id": str(i), "exclusive": True} for i in ids]


class Inventory:
    """Slow fake inventory; `flipping` is set once the RESERVED flip has begun."""

    def __init__(self, flip_seconds=FLIP_SECONDS):
        self.calls: list[tuple[list[str], str]] = []
        self.flipping = asyncio.Event()
        self.flip_seconds = flip_seconds

    async def __call__(self, ids, status, *, raise_on_failure=False, succeeded=None):
        self.calls.append(([str(i) for i in ids], status))
        if status == "RESERVED":
            self.flipping.set()
            await asyncio.sleep(self.flip_seconds)
            if succeeded is not None:
                succeeded.update(ids)
        return list(ids)


def _patches(inv, fork):
    async def fetch(ids, token):
        return _devices(ids)

    return (
        patch(f"{SVC}._fetch_devices", new=fetch),
        patch(f"{SVC}._fetch_devices_best_effort", new=_exclusive),
        patch(f"{SVC}._update_device_statuses", new=inv),
        patch(f"{SVC}._create_reservation_fork_best_effort", new=fork),
        patch(f"{SVC}._archive_reservation_fork_best_effort", new=AsyncMock()),
    )


def _body(device_ids):
    now = datetime.now(timezone.utc)
    return ReservationCreate(
        device_ids=list(device_ids),
        purpose="live pg cas",
        start_time=now,
        end_time=now + timedelta(hours=1),
    )


async def _status_of(session_factory, rid):
    async with session_factory() as s:
        return (
            await s.execute(select(Reservation.status).where(Reservation.id == rid))
        ).scalar_one()


async def _one_create_versus_cancel(session_factory, sc, cancel_after: float | None):
    """Run create and cancel concurrently. cancel_after None means "as soon as flipping".

    Returns (final_status, cancel_result_status, inventory calls, fork mock).
    """
    inv = Inventory()
    fork = AsyncMock()
    devices = [uuid.uuid4()]
    p1, p2, p3, p4, p5 = _patches(inv, fork)

    async def do_create():
        async with session_factory() as db:
            return await create_reservation(db, _body(devices), sc.user_id, "tok")

    async def do_cancel():
        await inv.flipping.wait()
        if cancel_after:
            await asyncio.sleep(cancel_after)
        async with session_factory() as db:
            rid = (
                (
                    await db.execute(
                        select(Reservation.id)
                        .where(Reservation.user_id == sc.user_id)
                        .order_by(Reservation.created_at.desc())
                    )
                )
                .scalars()
                .first()
            )
            return rid, await cancel_reservation(db, rid, sc.user_id, "tok")

    with p1, p2, p3, p4, p5:
        created, (rid, cancelled) = await asyncio.gather(do_create(), do_cancel())
    return rid, created, cancelled, inv, fork


async def test_create_versus_cancel_mid_flip_never_leaves_a_zombie_active(session_factory, scope):
    sc, foreign_before = scope
    rid, created, cancelled, inv, fork = await _one_create_versus_cancel(session_factory, sc, None)

    assert await _status_of(session_factory, rid) == CANCELLED
    assert created.status == CANCELLED
    assert cancelled.status == CANCELLED
    assert await sc.events("herd.reservations.created") == []
    assert await sc.events("herd.reservations.failed") == []
    assert len(await sc.events("herd.reservations.cancelled")) == 1
    fork.assert_not_called()
    # RESERVED was written by the create's flip; the loser reverted exactly those
    # devices (the cancel's own release may add an idempotent AVAILABLE too).
    assert inv.calls[0][1] == "RESERVED"
    assert all(status == "AVAILABLE" for _, status in inv.calls[1:])
    assert {d for ids, st in inv.calls[1:] for d in ids} == {str(d) for d in inv.calls[0][0]}
    assert await sc.foreign_snapshot() == foreign_before


async def test_create_versus_cancel_jittered_around_the_flip_end(session_factory, scope):
    """Fire the cancel at offsets straddling the create's commit so the row lock is contended."""
    sc, foreign_before = scope
    rng = random.Random(899)
    offsets = [None, 0.0] + [
        rng.uniform(FLIP_SECONDS - 0.05, FLIP_SECONDS + 0.05) for _ in range(6)
    ]
    for offset in offsets:
        # Fresh reservation ids per trial: clear this test's rows between trials.
        rid, created, cancelled, inv, fork = await _one_create_versus_cancel(
            session_factory, sc, offset
        )
        final = await _status_of(session_factory, rid)
        # The cancel succeeded, so the row is CANCELLED whichever side won the lock.
        assert final == CANCELLED, f"zombie {final} at offset {offset}"
        assert cancelled.status == CANCELLED
        created_events = [
            e
            for e in await sc.events("herd.reservations.created")
            if e.payload["reservation_id"] == str(rid)
        ]
        cancelled_events = [
            e
            for e in await sc.events("herd.reservations.cancelled")
            if e.payload["reservation_id"] == str(rid)
        ]
        assert len(cancelled_events) == 1
        assert len(created_events) <= 1
        if not created_events:
            fork.assert_not_called()
    assert await sc.foreign_snapshot() == foreign_before


async def test_auto_complete_versus_release_stages_exactly_one_terminal_event(
    session_factory, scope
):
    sc, foreign_before = scope
    rid = uuid.uuid4()
    async with session_factory() as s:
        row = Reservation(
            id=rid,
            user_id=sc.user_id,
            device_ids=[str(d) for d in sc.device_ids],
            topology_type=TopologyType.PHYSICAL,
            purpose="live pg cas",
            start_time=datetime.now(timezone.utc) - timedelta(hours=1),
            end_time=datetime.now(timezone.utc) + timedelta(hours=1),
            status=ACTIVE,
        )
        s.add(row)
        await s.commit()

    inv = Inventory(flip_seconds=0)
    fork = AsyncMock()
    p1, p2, p3, p4, p5 = _patches(inv, fork)
    barrier = asyncio.Barrier(2)

    async def sweep():
        async with session_factory() as db:
            rows = (
                (await db.execute(select(Reservation).where(Reservation.id == rid))).scalars().all()
            )
            await barrier.wait()
            done = await _complete_expired_rows(db, rows, datetime.now(timezone.utc))
            await db.commit()
            return done

    async def release():
        async with session_factory() as db:
            await barrier.wait()
            return await release_reservation(db, rid, sc.user_id, "tok")

    with p1, p2, p3, p4, p5:
        swept, released = await asyncio.gather(sweep(), release())

    assert await _status_of(session_factory, rid) == COMPLETED
    assert released.status == COMPLETED
    events = await sc.events("herd.reservations.completed")
    assert len(events) == 1
    # Exactly one writer owned the transition: either the sweep completed the row
    # or release did (in which case the sweep's list is empty), never both.
    release_won = len(swept) == 0
    sweep_won = len(swept) == 1
    assert release_won != sweep_won
    assert await sc.foreign_snapshot() == foreign_before


# --- The long-running declaration against the status writers (issue #1943) -------
#
# RES-LONGRUN-4: the declaration is one conditional UPDATE keyed by id, owner, and
# status, so a release that commits first leaves it matching nothing (409, nothing
# written), and neither a release nor a PATCH undoes it or is undone by it. Each
# overlap is staged, never left to timing (TESTING.md, issue #1473): the writer that
# goes first is stopped inside its transaction, holding the row, and the other is
# started and seen waiting on a lock in pg_stat_activity (by its own
# application_name) before the first is let go. Every connection carries a 5 s
# lock_timeout, so a regression fails instead of hanging.

_WAIT_SECONDS = 5.0


def _tagged_factory(tag: str):
    engine = create_async_engine(
        PG_DSN,
        connect_args={
            "server_settings": {
                "search_path": "reservations",
                "application_name": tag,
                "lock_timeout": "5000",
            }
        },
    )
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _wait_until_waiting_on_a_lock(session_factory, tag: str) -> None:
    deadline = asyncio.get_running_loop().time() + _WAIT_SECONDS
    while True:
        async with session_factory() as s:
            waiting = (
                await s.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE application_name = :tag AND wait_event_type = 'Lock'"
                    ),
                    {"tag": tag},
                )
            ).scalar_one()
        if waiting:
            return
        if asyncio.get_running_loop().time() > deadline:
            pytest.fail(f"{tag} never waited on the row lock within {_WAIT_SECONDS} s")
        await asyncio.sleep(0.02)


async def _insert_active(session_factory, user_id) -> uuid.UUID:
    rid = uuid.uuid4()
    now = datetime.now(timezone.utc)
    async with session_factory() as s:
        s.add(
            Reservation(
                id=rid,
                user_id=user_id,
                device_ids=[str(uuid.uuid4())],
                topology_type=TopologyType.PHYSICAL,
                purpose="live pg long-running",
                start_time=now - timedelta(hours=1),
                end_time=now + timedelta(hours=1),
                status=ACTIVE,
            )
        )
        await s.commit()
    return rid


async def _declaration(session_factory, rid):
    async with session_factory() as s:
        row = (
            await s.execute(
                select(
                    Reservation.status,
                    Reservation.purpose,
                    Reservation.long_running_declared_at,
                    Reservation.long_running_note,
                ).where(Reservation.id == rid)
            )
        ).one()
    return row.status, row.purpose, row.long_running_declared_at, row.long_running_note


async def _foreign_declarations(session_factory, user_id):
    async with session_factory() as s:
        rows = await s.execute(
            select(
                Reservation.id,
                Reservation.long_running_declared_at,
                Reservation.long_running_note,
            ).where(Reservation.user_id != user_id)
        )
        return {r.id: (r.long_running_declared_at, r.long_running_note) for r in rows}


def _gated_enqueue(subject: str):
    """An enqueue_event that, for `subject`, signals `inside` (the caller's status
    UPDATE has run and holds the row) and waits for `go` before staging the event."""
    from herd_common.outbox import enqueue_event as real_enqueue

    inside = asyncio.Event()
    go = asyncio.Event()
    passed = []

    async def gated(db, model, event_subject, payload, *args, **kwargs):
        if event_subject == subject:
            inside.set()
            await asyncio.wait_for(go.wait(), _WAIT_SECONDS)
            passed.append(event_subject)
        return await real_enqueue(db, model, event_subject, payload, *args, **kwargs)

    return gated, inside, go, passed


async def test_a_declaration_waiting_on_a_release_answers_409_and_writes_nothing(
    session_factory, scope
):
    from app.services.reservation_service import LongRunningStatusRefused, declare_long_running

    sc, foreign_before = scope
    foreign_declared = await _foreign_declarations(session_factory, sc.user_id)
    rid = await _insert_active(session_factory, sc.user_id)
    gated, inside, go, passed = _gated_enqueue("herd.reservations.completed")
    tag = f"lr-declare-{uuid.uuid4().hex[:8]}"
    declare_engine, declare_factory = _tagged_factory(tag)
    inv = Inventory(flip_seconds=0)
    p1, p2, p3, p4, p5 = _patches(inv, AsyncMock())

    async def release():
        async with session_factory() as db:
            return await release_reservation(db, rid, sc.user_id, "tok")

    async def declare():
        async with declare_factory() as db:
            return await declare_long_running(db, rid, sc.user_id, "lost the race")

    try:
        with p1, p2, p3, p4, p5, patch(f"{SVC}.enqueue_event", new=gated):
            releasing = asyncio.create_task(release())
            await asyncio.wait_for(inside.wait(), _WAIT_SECONDS)
            declaring = asyncio.create_task(declare())
            await _wait_until_waiting_on_a_lock(session_factory, tag)
            assert not releasing.done()
            go.set()
            released = await asyncio.wait_for(releasing, _WAIT_SECONDS)
            with pytest.raises(LongRunningStatusRefused):
                await asyncio.wait_for(declaring, _WAIT_SECONDS)
    finally:
        go.set()
        await declare_engine.dispose()

    assert passed == ["herd.reservations.completed"]
    assert released.status == COMPLETED
    status, _purpose, declared_at, note = await _declaration(session_factory, rid)
    assert (status, declared_at, note) == (COMPLETED, None, None)
    assert len(await sc.events("herd.reservations.completed")) == 1
    assert await sc.foreign_snapshot() == foreign_before
    assert await _foreign_declarations(session_factory, sc.user_id) == foreign_declared


async def test_a_release_waiting_on_a_declaration_keeps_it(session_factory, scope):
    from app.services.reservation_service import _write_long_running

    sc, foreign_before = scope
    rid = await _insert_active(session_factory, sc.user_id)
    tag = f"lr-release-{uuid.uuid4().hex[:8]}"
    release_engine, release_factory = _tagged_factory(tag)
    inv = Inventory(flip_seconds=0)
    p1, p2, p3, p4, p5 = _patches(inv, AsyncMock())
    when = datetime.now(timezone.utc)

    async def release():
        async with release_factory() as db:
            return await release_reservation(db, rid, sc.user_id, "tok")

    try:
        with p1, p2, p3, p4, p5:
            async with session_factory() as holder:
                wrote = await _write_long_running(
                    holder,
                    rid,
                    sc.user_id,
                    {"long_running_declared_at": when, "long_running_note": "declared first"},
                )
                assert wrote is True
                releasing = asyncio.create_task(release())
                await _wait_until_waiting_on_a_lock(session_factory, tag)
                await holder.commit()
            released = await asyncio.wait_for(releasing, _WAIT_SECONDS)
    finally:
        await release_engine.dispose()

    assert released.status == COMPLETED
    status, _purpose, declared_at, note = await _declaration(session_factory, rid)
    assert (status, declared_at, note) == (COMPLETED, when, "declared first")
    assert len(await sc.events("herd.reservations.completed")) == 1
    assert await sc.foreign_snapshot() == foreign_before


async def test_a_declaration_and_a_patch_in_either_order_keep_both(session_factory, scope):
    from app.schemas.reservation import ReservationUpdate
    from app.services.reservation_service import (
        _write_long_running,
        declare_long_running,
        update_reservation,
    )

    sc, foreign_before = scope

    # The PATCH holds the row (its status guard ran, its event waits at the gate)
    # while the declaration waits.
    first = await _insert_active(session_factory, sc.user_id)
    gated, inside, go, _passed = _gated_enqueue("herd.reservations.updated")
    tag = f"lr-after-patch-{uuid.uuid4().hex[:8]}"
    declare_engine, declare_factory = _tagged_factory(tag)

    async def patch_purpose(rid, factory):
        async with factory() as db:
            return await update_reservation(
                db, rid, sc.user_id, ReservationUpdate(purpose="patched"), token="tok"
            )

    async def declare():
        async with declare_factory() as db:
            return await declare_long_running(db, first, sc.user_id, "after the patch")

    try:
        with patch(f"{SVC}.enqueue_event", new=gated):
            patching = asyncio.create_task(patch_purpose(first, session_factory))
            await asyncio.wait_for(inside.wait(), _WAIT_SECONDS)
            declaring = asyncio.create_task(declare())
            await _wait_until_waiting_on_a_lock(session_factory, tag)
            go.set()
            await asyncio.wait_for(patching, _WAIT_SECONDS)
            declared = await asyncio.wait_for(declaring, _WAIT_SECONDS)
    finally:
        go.set()
        await declare_engine.dispose()
    assert declared.long_running_note == "after the patch"
    status, purpose, declared_at, note = await _declaration(session_factory, first)
    assert (status, purpose, note) == (ACTIVE, "patched", "after the patch")
    assert declared_at is not None

    # The declaration holds the row while the PATCH waits.
    second = await _insert_active(session_factory, sc.user_id)
    tag = f"lr-patch-after-{uuid.uuid4().hex[:8]}"
    patch_engine, patch_factory = _tagged_factory(tag)
    when = datetime.now(timezone.utc)
    try:
        async with session_factory() as holder:
            assert await _write_long_running(
                holder,
                second,
                sc.user_id,
                {"long_running_declared_at": when, "long_running_note": "before the patch"},
            )
            patching = asyncio.create_task(patch_purpose(second, patch_factory))
            await _wait_until_waiting_on_a_lock(session_factory, tag)
            await holder.commit()
        patched = await asyncio.wait_for(patching, _WAIT_SECONDS)
    finally:
        await patch_engine.dispose()
    assert patched.purpose == "patched"
    assert await _declaration(session_factory, second) == (
        ACTIVE,
        "patched",
        when,
        "before the patch",
    )
    assert await sc.foreign_snapshot() == foreign_before


async def test_a_release_and_a_declaration_released_together_never_leave_a_late_declaration(
    session_factory, scope
):
    """Both wait behind a third session's row lock and are let go together; whichever
    the database lets in first, a declaration that answered 409 wrote nothing, and
    one that answered 200 is on the row the release completed."""
    from app.services.reservation_service import LongRunningStatusRefused, declare_long_running

    sc, foreign_before = scope
    inv = Inventory(flip_seconds=0)
    p1, p2, p3, p4, p5 = _patches(inv, AsyncMock())
    outcomes = set()
    for trial in range(6):
        rid = await _insert_active(session_factory, sc.user_id)
        release_tag = f"lr-r{trial}-{uuid.uuid4().hex[:8]}"
        declare_tag = f"lr-d{trial}-{uuid.uuid4().hex[:8]}"
        release_engine, release_factory = _tagged_factory(release_tag)
        declare_engine, declare_factory = _tagged_factory(declare_tag)

        async def release():
            async with release_factory() as db:
                return await release_reservation(db, rid, sc.user_id, "tok")

        async def declare():
            async with declare_factory() as db:
                try:
                    return await declare_long_running(db, rid, sc.user_id, "together")
                except LongRunningStatusRefused:
                    return None

        try:
            with p1, p2, p3, p4, p5:
                async with session_factory() as holder:
                    await holder.execute(
                        select(Reservation.id).where(Reservation.id == rid).with_for_update()
                    )
                    tasks = [asyncio.create_task(release()), asyncio.create_task(declare())]
                    if trial % 2:
                        tasks.reverse()
                    await _wait_until_waiting_on_a_lock(session_factory, release_tag)
                    await _wait_until_waiting_on_a_lock(session_factory, declare_tag)
                    await holder.commit()
                results = await asyncio.wait_for(asyncio.gather(*tasks), _WAIT_SECONDS)
        finally:
            await release_engine.dispose()
            await declare_engine.dispose()
        released = next(r for r in results if r is not None and r.status == COMPLETED)
        declared = [r for r in results if r is not released]
        status, _purpose, declared_at, note = await _declaration(session_factory, rid)
        assert status == COMPLETED and released.status == COMPLETED
        if declared[0] is None:
            assert (declared_at, note) == (None, None)
            outcomes.add("refused")
        else:
            assert note == "together" and declared_at is not None
            outcomes.add("declared")
    assert await sc.foreign_snapshot() == foreign_before
    assert outcomes


# --- The real end is the winner's clock (issue #1938, RES-STATUS-4) ---------------------

# Each party's clock: release and cancel read `datetime.now` in reservation_service, so
# the module's datetime is replaced by one that answers the clock of the task asking.
_PARTY_CLOCK: contextvars.ContextVar[datetime] = contextvars.ContextVar("party_clock")


class _PartyDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        at = _PARTY_CLOCK.get()
        return at if tz is not None else at.replace(tzinfo=None)


async def _wait_until_waiting(app_name: str) -> None:
    """Poll pg_stat_activity until the backend named `app_name` waits on a lock; fail
    after ten seconds rather than proceed (issue #1473)."""
    engine = _make_engine()
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10
        async with engine.connect() as watch:
            while True:
                waiting = (
                    await watch.execute(
                        text(
                            "SELECT count(*) FROM pg_stat_activity"
                            " WHERE application_name = :n AND wait_event_type = 'Lock'"
                        ),
                        {"n": app_name},
                    )
                ).scalar_one()
                await watch.rollback()
                if waiting == 1:
                    return
                if loop.time() > deadline:
                    pytest.fail(f"{app_name} was never seen waiting on the row lock")
                await asyncio.sleep(0.02)
    finally:
        await engine.dispose()


def _party_engine(app_name: str):
    return create_async_engine(
        PG_DSN,
        connect_args={
            "server_settings": {
                "search_path": "reservations",
                "application_name": app_name,
                "lock_timeout": "10s",
            }
        },
    )


async def _insert_active_with_devices(session_factory, sc) -> uuid.UUID:
    rid = uuid.uuid4()
    async with session_factory() as s:
        s.add(
            Reservation(
                id=rid,
                user_id=sc.user_id,
                device_ids=[str(d) for d in sc.device_ids],
                topology_type=TopologyType.PHYSICAL,
                purpose="live pg ended_at",
                start_time=datetime.now(timezone.utc) - timedelta(hours=1),
                end_time=datetime.now(timezone.utc) + timedelta(hours=1),
                status=ACTIVE,
            )
        )
        await s.commit()
    return rid


async def _race_in_order(rid, parties: dict, order: list[str]) -> dict:
    """Hold the row, start the parties in `order`, each only once the one before is
    seen waiting on the row lock, then let the holder go. Returns each party's result.

    `parties` maps a name to (clock, coroutine function taking a session factory). The
    tag makes every run's application names unique, so a concurrent run of this suite
    against the same server is never mistaken for these parties."""
    tag = uuid.uuid4().hex[:8]
    holder_engine = _make_engine()
    engines = {name: _party_engine(f"herd-ended-at-{tag}-{name}") for name in parties}
    tasks: dict[str, asyncio.Task] = {}
    try:
        async with holder_engine.connect() as holder:
            trans = await holder.begin()
            await holder.execute(
                text("SELECT id FROM reservations WHERE id = :id FOR UPDATE"), {"id": rid}
            )
            for name in order:
                clock, run = parties[name]
                factory = async_sessionmaker(engines[name], expire_on_commit=False)

                async def _party(run=run, clock=clock, factory=factory):
                    _PARTY_CLOCK.set(clock)
                    return await run(factory)

                tasks[name] = asyncio.create_task(_party())
                await _wait_until_waiting(f"herd-ended-at-{tag}-{name}")
            held = not any(t.done() for t in tasks.values())
            await trans.commit()
        results = {name: await asyncio.wait_for(t, timeout=10) for name, t in tasks.items()}
    finally:
        for t in tasks.values():
            if not t.done():
                t.cancel()
        for engine in engines.values():
            await engine.dispose()
        await holder_engine.dispose()
    assert held, "a party finished while the holder still held the row"
    return results


async def _ended_at_of(session_factory, rid):
    async with session_factory() as s:
        return (
            await s.execute(
                select(Reservation.status, Reservation.ended_at).where(Reservation.id == rid)
            )
        ).one()


@pytest.mark.parametrize("first", ["release", "sweep"])
async def test_release_racing_the_sweep_stores_the_winners_end(session_factory, scope, first):
    sc, foreign_before = scope
    rid = await _insert_active_with_devices(session_factory, sc)
    release_clock = datetime.now(timezone.utc).replace(microsecond=111111)
    sweep_clock = release_clock + timedelta(seconds=17, microseconds=111111)

    async def release(factory):
        async with factory() as db:
            return await release_reservation(db, rid, sc.user_id, "tok")

    async def sweep(factory):
        async with factory() as db:
            rows = (
                (await db.execute(select(Reservation).where(Reservation.id == rid))).scalars().all()
            )
            done = await _complete_expired_rows(db, rows, sweep_clock)
            await db.commit()
            return done

    second = "sweep" if first == "release" else "release"
    inv = Inventory(flip_seconds=0)
    p1, p2, p3, p4, p5 = _patches(inv, AsyncMock())
    with p1, p2, p3, p4, p5, patch(f"{SVC}.datetime", _PartyDatetime):
        results = await _race_in_order(
            rid,
            {"release": (release_clock, release), "sweep": (sweep_clock, sweep)},
            [first, second],
        )

    sweep_won = len(results["sweep"]) == 1
    assert sweep_won == (first == "sweep")
    status, ended_at = await _ended_at_of(session_factory, rid)
    assert status == COMPLETED
    assert ended_at == (sweep_clock if sweep_won else release_clock)
    assert len(await sc.events("herd.reservations.completed")) == 1
    assert await sc.foreign_snapshot() == foreign_before


@pytest.mark.parametrize("first", ["cancel", "release"])
async def test_cancel_racing_release_stores_the_winners_end(session_factory, scope, first):
    sc, foreign_before = scope
    rid = await _insert_active_with_devices(session_factory, sc)
    cancel_clock = datetime.now(timezone.utc).replace(microsecond=222222)
    release_clock = cancel_clock + timedelta(seconds=29, microseconds=111111)

    async def cancel(factory):
        async with factory() as db:
            return await cancel_reservation(db, rid, sc.user_id, "tok")

    async def release(factory):
        async with factory() as db:
            return await release_reservation(db, rid, sc.user_id, "tok")

    second = "release" if first == "cancel" else "cancel"
    inv = Inventory(flip_seconds=0)
    p1, p2, p3, p4, p5 = _patches(inv, AsyncMock())
    with p1, p2, p3, p4, p5, patch(f"{SVC}.datetime", _PartyDatetime):
        await _race_in_order(
            rid,
            {"cancel": (cancel_clock, cancel), "release": (release_clock, release)},
            [first, second],
        )

    status, ended_at = await _ended_at_of(session_factory, rid)
    if first == "cancel":
        assert (status, ended_at) == (CANCELLED, cancel_clock)
        assert len(await sc.events("herd.reservations.cancelled")) == 1
        assert await sc.events("herd.reservations.completed") == []
    else:
        assert (status, ended_at) == (COMPLETED, release_clock)
        assert len(await sc.events("herd.reservations.completed")) == 1
        assert await sc.events("herd.reservations.cancelled") == []
    assert await sc.foreign_snapshot() == foreign_before


async def test_the_report_counts_an_ended_at_written_at_an_offset_as_its_instant(
    session_factory, scope
):
    """OPS-REPORT-2 on the real `timestamptz` column. A three-hour booking from 22:00
    UTC whose `ended_at` is written at -08:00 for 00:00 UTC the next day (16:00 local on
    the first) is read back as that instant and counted for two hours by a report built
    in a new session. Read as its wall time, it would fall before the start and count
    nothing. Every site stores a UTC clock, and SQLite drops the offset, so this case
    runs here and not in test_report_real_end.py. The window is in 2001, the report
    covers the whole table, and only this test's user's bucket is read."""
    sc, foreign_before = scope
    start = datetime(2001, 3, 2, 22, tzinfo=timezone.utc)
    real_end = start + timedelta(hours=2)
    at_offset = real_end.astimezone(timezone(timedelta(hours=-8)))
    assert (at_offset.hour, at_offset.day) == (16, 2)
    rid = uuid.uuid4()
    async with session_factory() as s:
        s.add(
            Reservation(
                id=rid,
                user_id=sc.user_id,
                device_ids=[str(d) for d in sc.device_ids],
                topology_type=TopologyType.PHYSICAL,
                purpose="live pg ended_at offset",
                start_time=start,
                end_time=start + timedelta(hours=3),
                ended_at=at_offset,
                status=COMPLETED,
            )
        )
        await s.commit()

    status, stored = await _ended_at_of(session_factory, rid)
    assert (status, stored) == (COMPLETED, real_end)
    async with session_factory() as s:
        report = await build_utilization_report(
            s,
            start - timedelta(days=1),
            start + timedelta(days=2),
            [COMPLETED],
            include_transit=False,
        )
    assert [b.hours for b in report.by_user if b.user_id == sc.user_id] == [2.0]
    assert await sc.foreign_snapshot() == foreign_before
