"""Postgres-live proof that a removal a membership row owes on an allocation is driven or
stays owed when the port's join moves to another allocation of the reservation
(WIRE-LEDGER-3, WIRE-LEDGER-6).

Invariant: while the removal of P1 from N1's number has neither succeeded nor been settled,
a FAILED row names N1, so N1 stays ACTIVE and its number stays assigned.
Proven with the real functions on PostgreSQL 16, on a ledger that already
holds another reservation's rows (an ACTIVE member on P1's own switch and a row owing a
removal at the attempts cap), asserted unchanged:

  - The staged sequences of _moved_join_stage.py, through the real reconcile, retry tick,
    teardown, admin re-drive, and picker.
  - Two passes on two connections write P1's join on N0 at once, two joins, two failures,
    or one of each, both seen waiting in pg_stat_activity on the pending join's row lock.
    Whichever commits first parks the pending join on N1, and the other finds it parked:
    one row on each allocation, and the next tick drives the removal once.
  - Another connection records the pending join ACTIVE on N1, or releases it, right after
    the join on N0 read it: the join is still recorded, on a row of its own.
  - The consumer's save against the retry tick, in both orders. The tick holds the pending
    join's claim and is inside its add on N1 when the save parks the row: the tick's
    failure is refused and the row still owes the removal. The save commits first, after
    the tick read the pending join: the tick's build claim is refused and it drives
    nothing on N1.
  - Two replicas' ticks run at once on the parked row: one drives the removal.
  - An uncommitted park is not visible: until the commit that also holds the join's own
    row, another connection reads the pending join on N1 as it was.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema of
its own, created and committed for the test and dropped after, whose tables are built from
the models; in the gate's `_gate-pg-live-tests` phase the suite writes nothing to the
gate's execution schema.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import threading
import uuid

import pytest
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import l2_membership_service as l2
from app.services.l2_membership_service import record_l2_failed, record_l2_membership_active
from app.services.nats_consumer import _reconcile_l2_memberships
from app.services.wiring_retry_service import run_wiring_retry_tick
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._held_allocation_stage import P1
from tests._moved_join_stage import (
    ACTIVE,
    CHANGES,
    OWED,
    PENDING,
    SEQUENCES,
    MovedJoinStage,
    a_join_whose_pending_join_changed_records_its_own_row,
    pending_join_over_an_owed_removal,
)

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


EXECUTION_SCHEMA = "execution"
VLAN = 2301
# The retry tick selects no row with this many attempts, whatever the configured cap.
ABOVE_THE_CAP = 1_000_000
WAIT_SECONDS = 30


def _engine(schema: str, app_name: str | None = None):
    settings = {"search_path": schema, "lock_timeout": "20s"}
    if app_name is not None:
        settings["application_name"] = app_name
    return create_async_engine(PG_DSN, connect_args={"server_settings": settings})


class LiveStage(MovedJoinStage):
    def __init__(self, engine, schema: str):
        super().__init__(async_sessionmaker(engine, expire_on_commit=False), VLAN)
        self.engine = engine
        self.schema_name = schema
        self.c = uuid.uuid4()
        # Set by a test: S1's add_to_vlan blocks until `release`, then answers a failure.
        self.gate: tuple[threading.Event, threading.Event] | None = None
        self.gate_expired = False

    def _execute(self, driver_path, action, context, **kwargs):
        if self.gate is not None and action == "add_to_vlan":
            entered, release = self.gate
            self.gate = None
            self.refuse.add((self.s1, "add_to_vlan"))
            entered.set()
            self.gate_expired = not release.wait(WAIT_SECONDS)
        return super()._execute(driver_path, action, context, **kwargs)

    async def seed_foreign(self) -> None:
        """Reservation C on S1: an ACTIVE member on another port, and another port's row
        owing a removal, both on C's own ACTIVE allocation."""
        async with self.sessions() as s:
            va = VlanAssignment(
                reservation_id=self.c,
                fabric_id=self.fabric,
                vlan_id=VLAN + 40,
                switch_device_ids=[self.s1],
                defined_switch_ids=[self.s1],
                created_switch_ids=[self.s1],
                status="ACTIVE",
            )
            s.add(va)
            await s.flush()
            for port, status, intended in (("0/0/9", *ACTIVE), ("0/0/8", *OWED)):
                s.add(
                    L2PortAssignment(
                        reservation_id=self.c,
                        vlan_assignment_id=va.id,
                        switch_device_id=uuid.UUID(self.s1),
                        port=port,
                        status=status,
                        intended=intended,
                        attempts=0 if status == "ACTIVE" else ABOVE_THE_CAP,
                    )
                )
            await s.commit()

    async def foreign(self) -> list[tuple]:
        async with self.sessions() as s:
            out = []
            for model in (L2PortAssignment, VlanAssignment):
                rows = await s.execute(
                    select(model.__table__).where(model.reservation_id == self.c).order_by(model.id)
                )
                out += [tuple(r) for r in rows]
            return out


@pytest.fixture
async def stage():
    execution = _engine(EXECUTION_SCHEMA)
    await assert_connected_schema(execution, EXECUTION_SCHEMA)
    name = f"moved_join_{uuid.uuid4().hex[:12]}"
    async with execution.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{name}"'))
    engine = _engine(name)
    try:
        await assert_connected_schema(engine, name)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        st = LiveStage(engine, name)
        await st.seed_foreign()
        before = await st.foreign()
        assert len(before) == 3
        yield st
        assert await st.foreign() == before
    finally:
        await engine.dispose()
        async with execution.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))
        await execution.dispose()


@pytest.mark.parametrize("sequence", list(SEQUENCES))
async def test_an_owed_removal_is_driven_or_stays_owed_when_the_join_moves(stage, sequence):
    await SEQUENCES[sequence](stage)


# --- two passes on the pending join at once ---


async def _all_waiting_on_a_lock(stage, app_name: str, tasks: list[asyncio.Task]) -> bool:
    """True once every task's connection waits on a lock; False when a task ended first.
    Bounded at 10 seconds."""
    query = text(
        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
        "AND datname = current_database() AND application_name = :app"
    )
    for _ in range(500):
        async with stage.engine.connect() as conn:
            if (await conn.execute(query, {"app": app_name})).scalar_one() == len(tasks):
                return True
        if any(t.done() for t in tasks):
            return False
        await asyncio.sleep(0.02)
    return False


async def _join(s, stage):
    return await record_l2_membership_active(s, stage.a, stage.n0, stage.s1, P1)


async def _join_failure(s, stage):
    return await record_l2_failed(
        s, stage.a, stage.n0, stage.s1, P1, 3, "add_to_vlan failed: boom", intended="ACTIVE"
    )


@pytest.mark.parametrize(
    "writers",
    [
        (_join, _join),
        (_join_failure, _join_failure),
        (_join, _join_failure),
        (_join_failure, _join),
    ],
    ids=["two_joins", "two_failures", "join_queued_first", "failure_queued_first"],
)
async def test_two_passes_writing_the_moved_join_leave_one_owed_row_and_one_join(stage, writers):
    p1 = await pending_join_over_an_owed_removal(stage)
    stage.join_components()
    app_name = f"moved-join-{uuid.uuid4().hex[:8]}"
    engine = _engine(stage.schema_name, app_name)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def run(write):
        async with sessions() as s:
            return await write(s, stage)

    tasks: list[asyncio.Task] = []
    try:
        async with stage.engine.connect() as holder:
            await holder.execute(
                select(L2PortAssignment.id).where(L2PortAssignment.id == p1).with_for_update()
            )
            for write in writers:
                tasks.append(asyncio.create_task(run(write)))
                assert await _all_waiting_on_a_lock(stage, app_name, tasks)
            await holder.rollback()
        written = await asyncio.wait_for(asyncio.gather(*tasks), timeout=WAIT_SECONDS)
    finally:
        await engine.dispose()
    rows = await stage.rows_of()
    assert {w.id for w in written} == {rows[stage.n0].id}
    await stage.check_owed_beside(PENDING if writers == (_join_failure,) * 2 else ACTIVE)
    assert await stage.row(p1) == (*OWED, stage.n1)
    stage.refuse = set()
    await stage.tick(P1, stage.far)
    assert stage.removals() == 1
    assert await stage.state() == {stage.n0: ACTIVE}
    await stage.check(held=False)


async def test_an_uncommitted_park_is_seen_by_no_other_connection(stage):
    """The park and the join's own row are one commit: with the park flushed and the insert
    not yet sent, another connection still reads the pending join on N1 and no row on N0."""
    p1 = await pending_join_over_an_owed_removal(stage)
    real, seen = l2.insert_live_row, []

    async def insert_after_a_look(db, row, what):
        seen.append(await stage.state())
        return await real(db, row, what)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(l2, "insert_live_row", insert_after_a_look)
        async with stage.sessions() as s:
            await _join(s, stage)
    assert seen == [{stage.n1: PENDING}]
    assert await stage.state() == {stage.n1: OWED, stage.n0: ACTIVE}
    assert await stage.row(p1) == (*OWED, stage.n1)


@pytest.mark.parametrize("frozen", [False, True], ids=["join", "frozen_join"])
@pytest.mark.parametrize("change", CHANGES)
async def test_a_join_whose_pending_join_changed_since_it_was_read_records_its_own_row(
    stage, change, frozen
):
    """The change commits on a second connection, inside the join's own transaction, between
    the statement that reads the row and the next one."""
    await a_join_whose_pending_join_changed_records_its_own_row(stage, change, frozen=frozen)


# --- the consumer's save against the retry tick ---


async def test_a_save_parks_the_pending_join_of_a_tick_whose_claim_has_ended(stage):
    """The tick started the pending join and is inside its add on N1, its claim ended, when
    the save's join lands on N0 and parks the row. The tick's add then fails: its write is
    refused, the row still owes the removal, and the next tick drives it once."""
    p1 = await pending_join_over_an_owed_removal(stage)
    stage.join_components()
    stage.refuse = set()
    entered, release = threading.Event(), threading.Event()
    stage.gate = (entered, release)
    wires = stage.wires(P1, stage.far)

    async def body(reader):
        tick = asyncio.create_task(run_wiring_retry_tick(stage.factory(), reader=reader))
        try:
            assert await asyncio.to_thread(entered.wait, WAIT_SECONDS)
            stage.refuse.clear()
            await stage.end_claims()
            await _reconcile_l2_memberships(stage.a, wires, reader.fresh(), stage.factory())
            assert await stage.state() == {stage.n1: OWED, stage.n0: ACTIVE}
            stage.refuse.add((stage.s1, "add_to_vlan"))
        finally:
            release.set()
        await asyncio.wait_for(tick, timeout=WAIT_SECONDS)

    await stage._run(wires, body)
    assert not stage.gate_expired
    assert ("add_to_vlan", stage.s1, P1, stage.vlan) in stage.drives
    assert stage.removals() == 0
    await stage.check_owed_beside(ACTIVE)
    assert (await stage.rows_of())[stage.n1].attempts == 0
    stage.refuse = set()
    await stage.tick(P1, stage.far)
    assert stage.removals() == 1
    assert (await stage.row(p1))[0] == "RELEASED"
    await stage.check(held=False)


async def test_a_tick_that_read_the_pending_join_before_the_save_drives_no_join_on_n1(stage):
    """The save commits after the tick selected the pending join and before the tick claims
    it: the row now intends a removal, so the build claim is refused, no call names N1 in
    that tick, and the next tick drives the removal once."""
    await pending_join_over_an_owed_removal(stage)
    stage.join_components()
    stage.refuse = set()
    wires = stage.wires(P1, stage.far)
    saved = []

    async def body(reader):
        real = reader.read_fork_intent

        async def intent_then_the_save(reservation_id):
            answer = await real(reservation_id)
            if not saved:
                saved.append(True)
                await _reconcile_l2_memberships(stage.a, wires, reader.fresh(), stage.factory())
            return answer

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                type(reader), "read_fork_intent", lambda self, rid: intent_then_the_save(rid)
            )
            await run_wiring_retry_tick(stage.factory(), reader=reader)

    await stage._run(wires, body)
    assert saved == [True]
    assert not [c for c in stage.drives if c[1:] == (stage.s1, P1, stage.vlan)]
    await stage.check_owed_beside(ACTIVE)
    await stage.tick(P1, stage.far)
    assert stage.removals() == 1
    await stage.check(held=False)


async def test_two_ticks_at_once_drive_the_owed_removal_once(stage):
    await pending_join_over_an_owed_removal(stage)
    stage.join_components()
    stage.refuse = set()
    await stage.save(P1, stage.far)
    await stage._run(
        stage.wires(P1, stage.far),
        lambda r: asyncio.gather(
            run_wiring_retry_tick(stage.factory(), reader=r),
            run_wiring_retry_tick(stage.factory(), reader=r),
        ),
    )
    assert stage.removals() == 1
    assert await stage.state() == {stage.n0: ACTIVE}
    await stage.check(held=False)
