"""Postgres-live proof that every L2 step acts on each live row of a port (issues #2203 and
#2176; WIRE-L2-2, WIRE-L2-8, WIRE-LEDGER-2).

Invariants: after one save without the port whose removals succeed, the reservation has no
ACTIVE row for it; and a pending join of a port that is ACTIVE on another allocation is
settled by the pass that meets it. Proven with the real functions on PostgreSQL 16:

  - the staged sequences of _port_rows_stage.py, through the real reconcile and retry tick;
  - a tick inside its add on N1, its claim ended, while a save parks that row and joins the
    port on N0, the add then landing: one ACTIVE row, the other owing its removal, and one
    save without the port, or the next tick, ends it;
  - the same, and then the port leaves and a row on a second number is recorded on it before
    the next tick: the removal from the landed add's number is driven all the same;
  - the same, with the parked row's removal driven by another tick before the add lands:
    the port comes to have two ACTIVE rows, and one save without it removes both;
  - two passes at once on one pending join beside an ACTIVE row, the second seen waiting on
    the row's lock while the first settles it: one settlement, one removal later;
  - a save that wants the port on N0 while a tick is inside its add on N1, its claim live:
    the save starts nothing and is not done; the add fails, and the save applied again
    settles N1's row.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema of
its own, created and committed for the test and dropped after, whose tables are built from
the models, so no running stack meets these rows. The schema holds foreign rows (an ACTIVE
member of S1 on another port, and a pending join at the attempts cap beside an ACTIVE row of
its port, which only its own passes may settle), asserted unchanged.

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
from app.services.nats_consumer import _reconcile_l2_memberships
from app.services.wiring_claim import ParkHolds
from app.services.wiring_retry_service import reattempt_reservation, run_wiring_retry_tick
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._held_allocation_stage import P1, P3
from tests._moved_join_stage import ACTIVE, OWED, PENDING
from tests._port_rows_stage import (
    SEQUENCES,
    PortRowsStage,
    the_two_allocations_hold_one_number,
)

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


EXECUTION_SCHEMA = "execution"
VLAN = 2401
# The retry tick selects no row with this many attempts, whatever the configured cap.
ABOVE_THE_CAP = 1_000_000
WAIT_SECONDS = 30


def _engine(schema: str):
    settings = {"search_path": schema, "lock_timeout": "20s", "application_name": schema}
    return create_async_engine(PG_DSN, connect_args={"server_settings": settings})


class LiveStage(PortRowsStage):
    def __init__(self, engine, schema: str, older_vlan: int | None = None):
        super().__init__(async_sessionmaker(engine, expire_on_commit=False), VLAN, older_vlan)
        self.schema_name = schema
        self.c = uuid.uuid4()
        # Set by a test: the next add_to_vlan of N1's number blocks until `release`.
        self.gate: tuple[threading.Event, threading.Event] | None = None
        self.gate_expired = False

    def _execute(self, driver_path, action, context, **kwargs):
        number = (kwargs.get("method_kwargs") or {}).get("vlan_id")
        if self.gate is not None and (action, number) == ("add_to_vlan", self.vlan):
            entered, release = self.gate
            self.gate = None
            entered.set()
            self.gate_expired = not release.wait(WAIT_SECONDS)
        return super()._execute(driver_path, action, context, **kwargs)

    async def seed_foreign(self) -> None:
        """Reservation C, whose rows no pass here may change."""
        async with self.sessions() as s:
            allocations = [
                VlanAssignment(
                    reservation_id=self.c,
                    fabric_id=uuid.uuid4(),
                    vlan_id=VLAN + offset,
                    switch_device_ids=[self.s1],
                    defined_switch_ids=[self.s1],
                    created_switch_ids=[self.s1],
                    status="ACTIVE",
                )
                for offset in (40, 41)
            ]
            s.add_all(allocations)
            await s.flush()
            first, second = (va.id for va in allocations)
            for port, (status, intended), allocation in (
                ("0/0/9", ACTIVE, first),
                ("0/0/8", ACTIVE, first),
                ("0/0/8", PENDING, second),
            ):
                s.add(
                    L2PortAssignment(
                        reservation_id=self.c,
                        vlan_assignment_id=allocation,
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

    async def waited_on(self) -> bool:
        """Whether a session of this test waits on a lock now."""
        async with self.sessions() as s:
            return bool(
                await s.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE application_name = :app AND wait_event_type = 'Lock'"
                    ),
                    {"app": self.schema_name},
                )
            )


@pytest.fixture
async def make_stage():
    """Builds the test's one stage, in a scratch schema dropped after the test."""
    execution = _engine(EXECUTION_SCHEMA)
    await assert_connected_schema(execution, EXECUTION_SCHEMA)
    name = f"port_rows_{uuid.uuid4().hex[:12]}"
    async with execution.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{name}"'))
    engine = _engine(name)
    built: list[tuple[LiveStage, list[tuple]]] = []

    async def make(older_vlan: int | None = None) -> LiveStage:
        stage = LiveStage(engine, name, older_vlan)
        await stage.seed_foreign()
        built.append((stage, await stage.foreign()))
        return stage

    try:
        await assert_connected_schema(engine, name)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        yield make
        ((stage, before),) = built
        assert len(before) == 5
        assert await stage.foreign() == before
    finally:
        await engine.dispose()
        async with execution.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))
        await execution.dispose()


@pytest.fixture
async def stage(make_stage) -> LiveStage:
    return await make_stage()


@pytest.mark.parametrize("sequence", list(SEQUENCES))
async def test_each_row_of_a_port_is_settled_on_its_own_allocation(stage, sequence):
    await SEQUENCES[sequence](stage)


@pytest.mark.parametrize("by", ["tick", "save"])
async def test_a_pending_join_whose_number_the_port_holds_is_released(make_stage, by):
    await the_two_allocations_hold_one_number(await make_stage(VLAN), by)


# --- a tick's add on N1 while a save joins the port on N0 ---


async def _add_lands_after(stage: LiveStage, wires, meanwhile, *, claim_ended=True) -> None:
    """P1's row is a pending join on N1. A tick has started it and is inside its add on N1
    when `meanwhile(reader)` runs to its end, by default after the tick's claim has ended (a
    holder slower than its claim allows); the add then succeeds and the tick ends."""
    entered, release = threading.Event(), threading.Event()
    stage.gate = (entered, release)

    async def body(reader):
        tick = asyncio.create_task(run_wiring_retry_tick(stage.factory(), reader=reader))
        try:
            assert await asyncio.to_thread(entered.wait, WAIT_SECONDS)
            if claim_ended:
                await stage.end_claims()
            await meanwhile(reader)
        finally:
            release.set()
        await asyncio.wait_for(tick, timeout=WAIT_SECONDS)

    await stage._run(wires, body)
    assert not stage.gate_expired


async def _pending_join_on_n1(stage: LiveStage) -> tuple[uuid.UUID, list[dict]]:
    await stage.seed()
    row = await stage.seed_row(P1, status="FAILED", last_error="add_to_vlan failed: boom")
    stage.join_components()
    return row, stage.wires(P1, stage.far)


@pytest.mark.parametrize("then", ["a_save_without_the_port", "a_tick"])
async def test_an_add_that_lands_after_a_save_parked_its_row_leaves_one_active_row(stage, then):
    row, wires = await _pending_join_on_n1(stage)

    async def the_save(reader):
        await _reconcile_l2_memberships(stage.a, wires, reader.fresh(), stage.factory())
        await stage.check_owed_beside(ACTIVE)

    await _add_lands_after(stage, wires, the_save)
    assert stage.port_calls() == [
        ("add_to_vlan", stage.older_vlan),
        ("add_to_vlan", stage.vlan),
    ]
    assert await stage.row(row) == (*OWED, stage.n1)
    await stage.check_owed_beside(ACTIVE)
    stage.drives.clear()
    if then == "a_tick":
        await stage.tick(P1, stage.far)
        assert stage.port_calls() == [("remove_from_vlan", stage.vlan)]
        assert await stage.state() == {stage.n0: ACTIVE}
        await stage.check(held=False)
        return
    await stage.save(stage.far)
    assert stage.port_calls() == [("remove_from_vlan", stage.older_vlan)]
    assert await stage.state() == {stage.n1: OWED}
    await stage.tick(stage.far)
    assert stage.port_calls()[1:] == [("remove_from_vlan", stage.vlan)]
    await stage.check(held=False)


@pytest.mark.parametrize("then", ["the_reservation_ends", "a_save_drops_the_port"])
async def test_a_join_that_lands_after_its_row_was_parked_has_its_removal_driven(stage, then):
    """The tick's add on N1 lands after a save joined the port on N0 and parked N1's row.
    The port then leaves, and a row on a second number is recorded on it before the next
    tick. The removal from N1 is driven once, and N1's row owes it until then."""
    _row, wires = await _pending_join_on_n1(stage)

    async def the_save(reader):
        await _reconcile_l2_memberships(stage.a, wires, reader.fresh(), stage.factory())
        await stage.check_the_ledger()

    await _add_lands_after(stage, wires, the_save)
    assert stage.on_the_port() == {stage.older_vlan, stage.vlan}
    if then == "a_save_drops_the_port":
        await stage.save(stage.far)
        second = await stage.a_second_number_on_the_port()
        await stage.tick(stage.far)
    await stage.freeze()
    await stage.teardown()
    if then == "the_reservation_ends":
        second = await stage.a_second_number_on_the_port()
        await stage.tick()
    assert stage.port_calls().count(("remove_from_vlan", stage.vlan)) == 1
    await stage.check_only({second})


async def test_two_active_rows_left_by_a_race_are_both_removed_by_one_save(stage):
    """The parked row's removal is driven, and the row RELEASED, before the add lands. N1
    has another member, so it is still ACTIVE and the add is recorded on a fresh row: P1 is
    ACTIVE on both. A save that keeps P1 changes neither; one without it removes both."""
    row, _wires = await _pending_join_on_n1(stage)
    await stage.seed_row(P3)
    wires = stage.wires(P1, P3, stage.far)

    async def the_save_then_another_tick(reader):
        await _reconcile_l2_memberships(stage.a, wires, reader.fresh(), stage.factory())
        assert await stage.state() == {stage.n1: OWED, stage.n0: ACTIVE}
        await run_wiring_retry_tick(stage.factory(), reader=reader)
        assert (await stage.row(row))[0] == "RELEASED"

    await _add_lands_after(stage, wires, the_save_then_another_tick)
    assert await stage.state() == {stage.n0: ACTIVE, stage.n1: ACTIVE}
    stage.drives.clear()
    await stage.save(P1, P3, stage.far)
    assert stage.port_calls() == []
    assert await stage.state() == {stage.n0: ACTIVE, stage.n1: ACTIVE}
    await stage.save(P3, stage.far)
    assert stage.port_calls() == [
        ("remove_from_vlan", stage.older_vlan),
        ("remove_from_vlan", stage.vlan),
    ]
    assert await stage.state() == {}
    assert await stage.state(P3) == {stage.n1: ACTIVE}


# --- two passes at once on one pending join ---


@pytest.mark.parametrize("other", ["manual_retry", "save"])
async def test_two_passes_at_once_settle_a_pending_join_once(stage, other):
    """The other pass has found the pending join when a tick selects it too. The tick
    locks the row and is let on to park it only once the other pass is seen waiting on
    that lock, so both have loaded it. One settlement: the other reads the row again."""
    await stage.two_rows(ACTIVE, PENDING, "n0_first")
    wires = stage.wires(P1, stage.far)
    found, settling, waited = asyncio.Event(), asyncio.Event(), []
    real_find, real_park = l2.pending_joins_beside_an_active_row, l2._park_moved_join

    async def find_then_wait(db, **which):
        rows = await real_find(db, **which)
        if not found.is_set():
            assert len(rows) == 1
            found.set()
            await asyncio.wait_for(settling.wait(), timeout=WAIT_SECONDS)
        return rows

    async def park_once_waited_on(db, row_id, allocation_id, **reason):
        if not settling.is_set():
            settling.set()
            async with asyncio.timeout(15):
                while not await stage.waited_on():
                    await asyncio.sleep(0.02)
            waited.append(True)
        return await real_park(db, row_id, allocation_id, **reason)

    async def the_other(reader):
        if other == "save":
            return await _reconcile_l2_memberships(stage.a, wires, reader.fresh(), stage.factory())
        return await reattempt_reservation(stage.a, stage.factory(), reader=reader)

    async def body(reader):
        overtaken = asyncio.create_task(the_other(reader))
        await asyncio.wait_for(found.wait(), timeout=WAIT_SECONDS)
        await run_wiring_retry_tick(stage.factory(), reader=reader)
        await asyncio.wait_for(overtaken, timeout=WAIT_SECONDS)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(l2, "pending_joins_beside_an_active_row", find_then_wait)
        mp.setattr(l2, "_park_moved_join", park_once_waited_on)
        await stage._run(wires, body)
    assert waited == [True]
    assert stage.port_calls() == []
    await stage.check_owed_beside(ACTIVE)
    await stage.tick(P1, stage.far)
    assert stage.port_calls() == [("remove_from_vlan", stage.vlan)]
    assert await stage.state() == {stage.n0: ACTIVE}


async def test_a_save_waits_for_a_join_a_tick_has_started_on_another_allocation(stage):
    """Two pending joins, on N0 and N1, and two writers. The tick is inside its add on N1
    when a save wants the port on N0: it drives nothing for the port, changes neither row,
    and is not done (`ParkHolds.opposed`). The add fails, and the tick goes on to its next
    row, the join on N0; the save applied again settles N1's row, whose removal the next tick
    drives."""
    # N1's row is the older one, so the tick drives it first and stops there.
    n0_row, n1_row = await stage.two_rows(PENDING, PENDING, "n1_first")
    wires = stage.wires(P1, stage.far)
    stage.refuse_numbers = {("add_to_vlan", stage.vlan)}
    holds = ParkHolds()

    async def the_save(reader):
        await _reconcile_l2_memberships(
            stage.a, wires, reader.fresh(), stage.factory(), holds=holds
        )
        assert await stage.state() == {stage.n0: PENDING, stage.n1: PENDING}
        assert set(stage.port_calls()) <= {("add_to_vlan", stage.vlan)}

    await _add_lands_after(stage, wires, the_save, claim_ended=False)
    assert holds.opposed == {(stage.s1, P1, str(stage.n1))}
    assert await stage.state() == {stage.n0: ACTIVE, stage.n1: PENDING}
    await stage.save(P1, stage.far)
    assert (await stage.row(n0_row))[:2] == ACTIVE
    assert await stage.row(n1_row) == (*OWED, stage.n1)
    await stage.check_owed_beside(ACTIVE)
    stage.drives.clear()
    await stage.tick(P1, stage.far)
    assert stage.port_calls() == [("remove_from_vlan", stage.vlan)]
    await stage.check(held=False)
