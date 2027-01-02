"""Postgres-live proof that a released VLAN number waits for its delete (WIRE-VLAN-14).

Proven with the real functions on PostgreSQL 16:

  - the steps, the endings, and the cut-off passes of `_number_hold_stage.py`, for every pass that
    releases an allocation and for the undo of a definition that was not recorded;
  - the hold an undo takes waits for an assignment that is not committed yet, and the question
    asked after it finds that assignment;
  - a release beside an assignment, beside another pass that releases the same allocation, beside
    the retry tick, and beside the end of the reservation, many rounds each: at rest every VLAN an
    ACTIVE allocation lists is on its switch, and no number is held;
  - the picker reads the held rows through their index, and not the table's history;
  - migration 0039 on a table that holds rows: none holds a number, and the downgrade drops the
    column and the index.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema of its
own, whose tables are built from the models and which also holds another reservation's rows (a
member, and a removal at the attempts cap that no pass selects), asserted unchanged.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import random
import time
import uuid

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from app.database import Base
from app.models.vlan_assignment import VlanAssignment
from app.services import vlan_service
from app.services.vlan_service import FabricResolver, find_superseding_allocation
from herd_common import advisory_lock
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._held_allocation_stage import P1, P3
from tests._migration_module import load_migration
from tests._number_hold_stage import (
    CALLERS,
    GIVEN_UP,
    HoldStage,
    a_cut_off_pass_frees_the_number_by_its_time,
    a_delete_given_up_frees_the_number,
    every_step_counts_the_number,
)
from tests._two_connections import engine_on, rows_of_reservation, seed_foreign

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


ROUNDS = 25


@pytest.fixture
async def sessions():
    async with scratch_schema(PG_DSN, Base.metadata, "held") as schema:
        engine = engine_on(PG_DSN, schema)
        try:
            await assert_connected_schema(engine, schema)
            maker = async_sessionmaker(engine, expire_on_commit=False)
            foreign = await seed_foreign(maker)
            before = await rows_of_reservation(maker, foreign)
            assert len(before) == 3
            yield maker
            assert await rows_of_reservation(maker, foreign) == before
        finally:
            await engine.dispose()


@pytest.fixture
def stage(sessions):
    return HoldStage(sessions)


@pytest.mark.parametrize("caller", CALLERS)
async def test_the_number_is_counted_at_every_step_of_its_delete(stage, caller):
    await every_step_counts_the_number(stage, caller)


@pytest.mark.parametrize("how", GIVEN_UP)
async def test_a_delete_that_is_given_up_frees_the_number(stage, how):
    await a_delete_given_up_frees_the_number(stage, how)


@pytest.mark.parametrize("caller", ["a_save", "an_undo"])
async def test_a_pass_that_is_cut_off_frees_the_number_by_its_time(sessions, caller):
    first = index = 1 if caller == "an_undo" else 0
    while await a_cut_off_pass_frees_the_number_by_its_time(HoldStage(sessions), caller, index):
        index += 1
    assert index == (11 if first else 19)


async def test_an_undo_s_hold_waits_for_an_assignment_under_way(stage, sessions):
    """The number is free, and an assignment has chosen it and not committed: the hold waits for
    the allocation lock, and the question asked after it finds the assignment."""
    await stage.seed_n1()
    await stage.alter_n1(status="RELEASED", defined_switch_ids=[], created_switch_ids=[])
    async with sessions() as picking, sessions() as undoing:
        await advisory_lock.xact_lock(picking, vlan_service._ALLOCATION_LOCK_KEY)
        picking.add(
            VlanAssignment(
                reservation_id=uuid.uuid4(),
                fabric_id=stage.fabric,
                vlan_id=stage.vlan,
                switch_device_ids=[stage.s1],
                status="ACTIVE",
            )
        )
        await picking.flush()
        hold = asyncio.create_task(vlan_service.hold_released_number(undoing, stage.n1, stage.s1))
        done, _ = await asyncio.wait({hold}, timeout=0.5)
        assert not done, "the hold did not wait for the assignment"
        await picking.commit()
        assert await hold is not None
        row = await undoing.get(VlanAssignment, stage.n1)
        found = await find_superseding_allocation(
            undoing, row, [stage.s1], FabricResolver(stage.fabric_id)
        )
    assert found is not None


class SlowStage(HoldStage):
    """A switch takes a moment for each call, so two passes meet at every step."""

    def _execute(self, *args, **kwargs):
        time.sleep(self.rng.random() * 0.003)
        out = super()._execute(*args, **kwargs)
        time.sleep(self.rng.random() * 0.003)
        return out


async def _a_save_that_assigns(stage):
    await stage.save_beside((stage.s1, P3), res=stage.other)


BESIDE = {
    "an_assignment": _a_save_that_assigns,
    "another_release": lambda stage: stage.save_beside(),
    "the_tick": lambda stage: stage.tick_beside(),
    "the_end": lambda stage: stage.end_beside(),
}


@pytest.mark.parametrize("beside", BESIDE)
async def test_a_release_agrees_with_the_switch_at_rest_whatever_runs_beside_it(sessions, beside):
    rng = random.Random(beside)
    for round_ in range(ROUNDS):
        stage = SlowStage(sessions)
        stage.rng, stage.other = rng, str(uuid.uuid4())
        await stage.seed_n1()
        await stage.seed_row(P1)

        async def _later(body, most):
            await asyncio.sleep(rng.random() * most)
            await body

        passes = [_later(stage.save_beside(), 0.02), _later(BESIDE[beside](stage), 0.1)]
        if beside != "an_assignment":
            passes.append(_later(_a_save_that_assigns(stage), 0.1))
        with stage.stand_ins():
            await asyncio.wait_for(
                asyncio.gather(*(asyncio.create_task(one) for one in passes)), 60
            )
        assert await stage.disagreements() == [], round_
        assert await stage.n1_status() == "RELEASED" and await stage.held_until() is None
        async with sessions() as s:  # the next round's component is another one
            await s.execute(
                update(VlanAssignment)
                .where(VlanAssignment.reservation_id == uuid.UUID(stage.other))
                .values(status="RELEASED", defined_switch_ids=[], created_switch_ids=[])
            )
            await s.commit()


async def test_the_picker_reads_the_held_rows_and_not_the_history(sessions):
    row = (
        "INSERT INTO vlan_assignments (id, reservation_id, fabric_id, vlan_id, switch_device_ids,"
        " defined_switch_ids, created_switch_ids, status, number_held_until) SELECT"
        " gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 5, '[]', '[]', '[]', {}"
    )
    async with sessions() as s:
        await s.execute(text(row.format("'RELEASED', NULL FROM generate_series(1, 20000)")))
        await s.execute(text(row.format("'ACTIVE', NULL FROM generate_series(1, 50)")))
        await s.commit()
        await s.execute(text("ANALYZE vlan_assignments"))
        counted = select(VlanAssignment.id).where(
            (VlanAssignment.status == "ACTIVE") | vlan_service.number_held()
        )
        sql = counted.compile(dialect=s.bind.dialect, compile_kwargs={"literal_binds": True})
        plan = "\n".join((await s.execute(text(f"EXPLAIN {sql}"))).scalars())
    assert "ix_vlan_assignments_number_held" in plan and "Seq Scan" not in plan, plan


async def test_the_migration_adds_the_hold_to_rows_that_are_there(stage, sessions):
    migration = load_migration("0039_a_released_number_is_held_while_it_is_deleted")
    await stage.seed_n1()

    async def _run(step):
        async with sessions() as s:

            def _migrate(session):
                with Operations.context(MigrationContext.configure(session.connection())):
                    step()

            await s.run_sync(_migrate)
            await s.commit()

    async def _named(table: str, column: str) -> bool:
        async with sessions() as s:
            sql = (
                f"SELECT count(*) FROM {table} WHERE {column} IN"
                " ('number_held_until', 'ix_vlan_assignments_number_held')"
                f" AND {'table_schema' if 'columns' in table else 'schemaname'} = current_schema()"
            )
            return bool(await s.scalar(text(sql)))

    await _run(migration.downgrade)
    assert not await _named("information_schema.columns", "column_name")
    assert not await _named("pg_indexes", "indexname")
    await _run(migration.upgrade)
    assert await _named("information_schema.columns", "column_name")
    assert await _named("pg_indexes", "indexname")
    assert await stage.held_until() is None
