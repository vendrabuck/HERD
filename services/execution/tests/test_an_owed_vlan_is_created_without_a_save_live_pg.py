"""Postgres-live proof that an owed create_vlan is tried again without a save (WIRE-VLAN-15).

Proven with the real functions on PostgreSQL 16:

  - the case of #2664, for each way a create fails, through the tick and through the manual retry;
  - a tick beside another worker's tick, a manual retry, a save, a save that takes the switch off
    the path, and the end of the reservation, many rounds each, once with the reservation's pass
    slot as what keeps them apart (its advisory lock, as between two processes) and once with the
    claim alone: no switch is asked to create or delete one VLAN twice at once, and at rest the
    switches hold what the allocations say;
  - a create beside the delete of the same VLAN on the same switch, at every step of the delete and
    at random, many rounds;
  - the read of what is owed goes through an index and not through the released rows;
  - migration 0040 on a table that holds rows.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema of its
own, whose tables are built from the models and which also holds another reservation's rows (a
member, and a removal at the attempts cap that no pass selects), asserted unchanged.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import random
import uuid
from contextlib import asynccontextmanager, nullcontext
from unittest.mock import patch

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from app.database import Base
from app.models.vlan_assignment import VlanAssignment
from app.services import nats_consumer
from app.services.vlan_define import DefineRecord, owed_switches
from app.services.vlan_define_retry import owed_defines
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import event, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._held_allocation_stage import P1, P3
from tests._migration_module import load_migration
from tests._owed_define_stage import (
    FAILURES,
    PathStage,
    a_create_that_failed_once,
    statements,
    the_vlan_is_there,
)
from tests._two_connections import engine_on, rows_of_reservation, seed_foreign

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


ROUNDS = 15


@pytest.fixture
async def sessions():
    async with scratch_schema(PG_DSN, Base.metadata, "owed") as schema:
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
    return PathStage(sessions)


@pytest.mark.parametrize("channel", ["tick", "manual_retry"])
@pytest.mark.parametrize("how", FAILURES)
async def test_a_create_that_failed_on_a_switch_between_is_made_without_a_save(stage, how, channel):
    await a_create_that_failed_once(stage, how)
    await getattr(stage, channel)(*stage.path(stage.t1))
    await the_vlan_is_there(stage)


def _another_process(_reservation_id):
    return asyncio.Lock()


@asynccontextmanager
async def _slot_of_nobody(_factory, _reservation_id, *, wait=True):
    yield nats_consumer.WiringPassSlot(True)


# What keeps two passes apart: the slot's advisory lock, its in-process lock being of no use
# between two workers; or, where a pass takes no slot, the claim.
APART = {
    "the_slot": lambda: patch.object(nats_consumer, "_wiring_pass_lock", _another_process),
    "the_claim": lambda: patch.object(nats_consumer, "wiring_pass_slot", _slot_of_nobody),
}


def _path(stage):
    return stage.path(stage.t1)


BESIDE = {
    "another_tick": lambda stage: stage.tick_beside(*_path(stage)),
    "a_manual_retry": lambda stage: stage.retry_beside(*_path(stage)),
    "a_save": lambda stage: stage.save_beside(*_path(stage), (stage.t1, P3)),
    "a_save_without_it": lambda stage: stage.save_beside(*stage.path()),
    "the_end": lambda stage: stage.end_beside(),
}


async def _all_at_once(rng, *passes) -> None:
    async def _later(body):
        await asyncio.sleep(rng.random() * 0.05)
        await body

    await asyncio.wait_for(
        asyncio.gather(*(asyncio.create_task(_later(one)) for one in passes)), 60
    )


async def _agrees(stage) -> None:
    """The switches hold what the reservation's allocation says, and nothing else."""
    row = await stage.allocation_row()
    defined = row.defined_switch_ids if row.status == "ACTIVE" else []
    assert stage.vlans == {(s, row.vlan_id) for s in defined}


@pytest.mark.parametrize("apart", APART)
@pytest.mark.parametrize("beside", BESIDE)
async def test_two_passes_that_meet_on_a_create(sessions, beside, apart):
    rng = random.Random(f"{beside} {apart}")
    for round_ in range(ROUNDS):
        stage = PathStage(sessions)
        await a_create_that_failed_once(stage, "the_login_is_refused")
        stage.rng = rng
        made = len(stage.asked)
        with APART[apart](), stage.stand_ins():
            await _all_at_once(rng, stage.tick_beside(*_path(stage)), BESIDE[beside](stage))
        assert stage.meetings == [], round_
        await _agrees(stage)
        asked = stage.asked[made:].count(stage.t1)
        if beside == "the_end":
            await stage.tick()
            await _agrees(stage)
            assert stage.vlans == set() and await stage.switch_rows() == {}, round_
        elif beside == "a_save_without_it":
            assert await stage.switch_rows() == {} and asked <= 1, round_
            assert stage.t1 not in (await stage.allocation_row()).switch_device_ids
        else:
            assert asked == 1, round_
            await the_vlan_is_there(stage)
            await stage.tick(*_path(stage), (stage.t1, P3))  # a port that waited for the claim
            ports = await stage.port_rows()
            assert {status for _, status in ports} == {"ACTIVE"} and stage.asked[made:] == [
                stage.t1
            ]
        await stage.finish()
        assert stage.vlans == set()


async def _another_reservation_on(stage, switch: str) -> uuid.UUID:
    """An ACTIVE allocation of N1's number, whose scope gains `switch` now; its one port is
    elsewhere."""
    va = await stage.new_allocation(
        stage.vlan,
        frozen=False,
        fabric_id=uuid.uuid4(),
        switch_device_ids=[switch, stage.t2],
        defined_switch_ids=[stage.t2],
        created_switch_ids=[],
    )
    await stage.seed_row(P3, switch=stage.t2, vlan_assignment_id=va, reservation_id=uuid.uuid4())
    return va


async def _owes(stage, va) -> list[str]:
    async with stage.sessions() as s:
        return owed_switches(await s.get(VlanAssignment, va))


async def _let_go(stage, va) -> None:
    async with stage.sessions() as s:
        await s.execute(
            update(VlanAssignment).where(VlanAssignment.id == va).values(status="RELEASED")
        )
        await s.commit()


async def test_a_tick_at_each_step_of_the_delete_of_its_vlan_waits_for_it(sessions):
    """The scope gains the switch after the release asked whether the number is in use."""
    stage = PathStage(sessions)
    wires = ((stage.s1, P3), (stage.t2, P1))
    await stage.seed_n1()
    await stage.seed_row(P1)
    beside, created = [], []

    async def _at(step):
        if step == "after the question":
            beside.append(await _another_reservation_on(stage, stage.s1))
        if beside:
            before = len(stage.asked)
            await stage.tick_beside(*wires)
            created.append(len(stage.asked) - before)

    with stage.stopped(_at), stage.stand_ins():
        await stage.save_beside()
    assert stage.meetings == [] and len(created) > 8 and sum(created) == 0
    assert await _owes(stage, beside[0]) == [stage.s1]
    await stage.tick(*wires)
    assert await _owes(stage, beside[0]) == [] and (stage.s1, stage.vlan) in stage.vlans


async def test_a_delete_that_comes_to_a_create_under_way_leaves_the_vlan(sessions):
    """The create has started when the release asks: the VLAN is in use, and stays."""
    stage = PathStage(sessions)
    wires = ((stage.s1, P3), (stage.t2, P1))
    await stage.seed_n1()
    await stage.seed_row(P1)
    va = await _another_reservation_on(stage, stage.s1)
    real = nats_consumer._run_driver_with_retry

    async def _released_first(path, action, *args, **kwargs):
        if action == "create_vlan":
            await stage.save_beside()
        return await real(path, action, *args, **kwargs)

    with patch.object(nats_consumer, "_run_driver_with_retry", _released_first):
        await stage.tick(*wires)
    assert await stage.n1_status() == "RELEASED" and stage.meetings == []
    assert await _owes(stage, va) == [] and (stage.s1, stage.vlan) in stage.vlans


async def test_a_create_and_a_delete_of_one_vlan_never_meet_on_a_switch(sessions):
    """In every other round the scope gains the switch right after the release asked whether the
    number is in use, so the delete is driven, and the ticks come to it at some step of it."""
    rng = random.Random("a delete")
    deleted = 0
    for round_ in range(ROUNDS):
        stage = PathStage(sessions)
        stage.rng = rng
        wires = ((stage.s1, P3), (stage.t2, P1))
        await stage.seed_n1()
        await stage.seed_row(P1)
        beside, asked = [], asyncio.Event()

        async def _at(step):
            if step == "after the question":
                asked.set()

        async def _gains_the_switch():
            if round_ % 2:
                await asked.wait()
            beside.append(await _another_reservation_on(stage, stage.s1))
            for _ in range(4):
                await asyncio.sleep(rng.random() * 0.02)
                await stage.tick_beside(*wires)

        with stage.stopped(_at), stage.stand_ins():
            await _all_at_once(rng, stage.save_beside(), _gains_the_switch())
        assert stage.meetings == [], round_
        drove = (stage.s1, "delete_vlan") in stage.calls
        assert drove or not round_ % 2, round_
        deleted += drove
        await stage.tick(*wires)
        assert await _owes(stage, beside[0]) == [], round_
        assert (stage.s1, stage.vlan) in stage.vlans, round_
        await _let_go(stage, beside[0])
    assert deleted >= ROUNDS // 2


async def test_a_tick_of_a_healthy_lab_sends_one_statement_more(stage, sessions):
    path = _path(stage)
    await stage.save(*path)
    stage.calls.clear()

    async def _no_defines(_factory):
        return []

    counts = []
    for without in (
        patch("app.services.wiring_retry_service.due_defines", new=_no_defines),
        nullcontext(),
    ):
        with without, statements(sessions.kw["bind"]) as sent:
            await stage.tick(*path)
        counts.append(len(sent))
    assert counts[1] - counts[0] == 1 and stage.calls == []


async def test_what_is_owed_is_read_through_an_index_and_not_the_history(sessions):
    row = (
        "INSERT INTO vlan_assignments (id, reservation_id, fabric_id, vlan_id, switch_device_ids,"
        " defined_switch_ids, created_switch_ids, status) SELECT"
        " gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 5, '[\"a\"]', {}, '[]',"
        " {} FROM generate_series(1, {})"
    )
    async with sessions() as s:
        await s.execute(text(row.format("'[]'", "'RELEASED'", 20000)))
        await s.execute(text(row.format("'[\"a\"]'", "'ACTIVE'", 50)))
        await s.commit()
        await s.execute(text("ANALYZE vlan_assignments"))
        sent = []
        engine = sessions.kw["bind"].sync_engine
        event.listen(engine, "before_cursor_execute", note := lambda *a: sent.append(a[2:4]))
        assert await owed_defines(s) == []
        event.remove(engine, "before_cursor_execute", note)
        ((sql, values),) = sent
        explained = await (await s.connection()).exec_driver_sql(f"EXPLAIN {sql}", values)
        plan = "\n".join(explained.scalars())
    assert "Seq Scan on vlan_assignments" not in plan, plan


async def test_the_migration_adds_an_empty_record_to_rows_that_are_there(stage, sessions):
    """Down and up again over a row that owes a create: it reads as never asked, and is made."""
    migration = load_migration("0040_what_is_known_of_an_owed_vlan_definition")
    await a_create_that_failed_once(stage, "the_login_is_refused")

    async def _run(step):
        async with sessions() as s:

            def _migrate(session):
                with Operations.context(MigrationContext.configure(session.connection())):
                    step()

            await s.run_sync(_migrate)
            await s.commit()

    async def _column():
        async with sessions() as s:
            sql = (
                "SELECT is_nullable, column_default FROM information_schema.columns WHERE"
                " column_name = 'define_records' AND table_schema = current_schema()"
            )
            return [tuple(row) for row in await s.execute(text(sql))]

    await _run(migration.downgrade)
    assert await _column() == []
    await _run(migration.upgrade)
    assert await _column() == [("YES", None)]
    async with sessions() as s:
        stored = select(text("define_records::text")).select_from(VlanAssignment.__table__)
        assert set(await s.scalars(stored)) == {None}
        others = VlanAssignment.reservation_id != uuid.UUID(stage.a)
        await s.execute(update(VlanAssignment).where(others).values(define_records={}))
        await s.commit()
    assert await stage.record(stage.t1) == DefineRecord()
    await stage.tick(*_path(stage))
    await the_vlan_is_there(stage)
