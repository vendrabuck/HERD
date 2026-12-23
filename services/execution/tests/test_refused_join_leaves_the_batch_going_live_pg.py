"""Postgres-live proof that a pending join the picker refuses a VLAN number is that row's
failure alone (issue #2190, WIRE-RETRY-8).

The staged batch of _refused_join_stage.py, on PostgreSQL 16, where the picker's advisory
lock, the row locks, and SKIP LOCKED are real, through the real retry tick, manual retry,
reconcile, and picker, with every number of the component assigned:

  - one tick, then the next: the refused row holds the reason and one more attempt, every
    other row of the batch is settled, and the next tick joins the port on a number the
    first one freed;
  - two ticks at once, and a tick beside a manual retry, both refused before either
    records it, the second seen waiting on the row lock while the first writes: the
    refusal is recorded once, and each removal, join, and VLAN delete of the batch is
    driven once;
  - a save that writes the row between a tick's refusal and its record of it (the join
    succeeds, fails, or the port is dropped): the row stays as the save left it;
  - another writer's failure of the row, uncommitted when the tick comes to record the
    refusal and committed while the tick is seen waiting on the row lock: the tick reads
    the row again under the lock and leaves that failure.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema of
its own, created and committed for the test and dropped after, whose tables are built from
the models, so the ticks here never meet the gate's execution schema. The schema holds
another reservation's rows (an ACTIVE allocation with an ACTIVE member on the full
component's switch, and an allocation with a row at the attempts cap owing a removal, in a
third component), asserted unchanged after every test.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._held_allocation_stage import P1
from tests._refused_join_stage import (
    B_VLAN,
    C_VLAN,
    NIL,
    SAVES,
    SEEDED_ATTEMPTS,
    RefusedJoinStage,
    after_each_pick,
    tick_overtaken_by,
)

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


EXECUTION_SCHEMA = "execution"
# The retry tick selects no row with this many attempts, whatever the configured cap.
ABOVE_THE_CAP = 1_000_000
FOREIGN_VLAN = 103
REFUSED = (
    "FAILED",
    "ACTIVE",
    SEEDED_ATTEMPTS + 1,
    "no free VLAN number in the switch's cabling component",
    None,
    NIL,
)


def _engine(schema: str):
    settings = {"search_path": schema, "lock_timeout": "5s", "application_name": schema}
    return create_async_engine(PG_DSN, connect_args={"server_settings": settings})


class _LiveStage(RefusedJoinStage):
    async def seed_foreign(self) -> None:
        """Reservation E, whose rows no pass here may change."""
        self.e = str(uuid.uuid4())
        near = await self.allocation(self.e, FOREIGN_VLAN, self.s1)
        await self.failed_row(
            self.e, self.s1, "0/9/1", "ACTIVE", near, status="ACTIVE", attempts=0, last_error=None
        )
        far_switch = str(uuid.uuid4())
        async with self.sessions() as s:
            far = VlanAssignment(
                reservation_id=uuid.UUID(self.e),
                fabric_id=uuid.uuid4(),
                vlan_id=FOREIGN_VLAN,
                switch_device_ids=[],
                defined_switch_ids=[],
                created_switch_ids=[],
                status="ACTIVE",
            )
            s.add(far)
            await s.commit()
        await self.failed_row(
            self.e, far_switch, "0/9/2", "RELEASED", far.id, attempts=ABOVE_THE_CAP
        )
        self.foreign_before = await self.foreign()

    async def waited_on(self) -> bool:
        """Whether a session of this test waits on a lock now."""
        async with self.sessions() as s:
            return bool(
                await s.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE application_name = :app AND wait_event_type = 'Lock'"
                    ),
                    {"app": self.app_name},
                )
            )

    async def foreign(self) -> list[tuple]:
        """Every column of E's rows and allocations."""
        out: list[tuple] = []
        async with self.sessions() as s:
            for model in (L2PortAssignment, VlanAssignment):
                rows = await s.execute(
                    select(*model.__table__.c)
                    .where(model.reservation_id == uuid.UUID(self.e))
                    .order_by(model.id)
                )
                out.extend(tuple(map(str, row)) for row in rows)
        return out


@pytest.fixture
async def stage():
    execution = _engine(EXECUTION_SCHEMA)
    await assert_connected_schema(execution, EXECUTION_SCHEMA)
    name = f"ledger_refused_{uuid.uuid4().hex[:12]}"
    async with execution.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{name}"'))
    engine = _engine(name)
    try:
        await assert_connected_schema(engine, name)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        live = _LiveStage(async_sessionmaker(engine, expire_on_commit=False))
        live.app_name = name
        await live.seed_foreign()
        yield live
        assert len(live.foreign_before) == 4
        assert await live.foreign() == live.foreign_before
    finally:
        await engine.dispose()
        async with execution.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))
        await execution.dispose()


async def test_a_tick_records_the_refusal_and_drives_the_rest_of_the_batch(stage):
    await stage.seed_batch()
    stats = await stage.tick(*stage.wired)
    assert await stage.written(stage.refused) == REFUSED
    await stage.check_the_rest_of_the_batch()
    assert (stats["rows_due"], stats["rows_retried"]) == (5, 5)

    await stage.tick(*stage.wired)
    assert (await stage.get(stage.refused)).status == "ACTIVE"
    assert await stage.vlan_of(stage.refused) in (B_VLAN, C_VLAN)


@pytest.mark.parametrize("beside", ["another_tick", "a_manual_retry"])
async def test_two_passes_at_once_record_the_refusal_once_and_drive_nothing_twice(
    stage, beside, caplog
):
    await stage.seed_batch()
    first, _second = await stage.at_once(
        *stage.wired, waited_on=stage.waited_on, manual=beside == "a_manual_retry"
    )
    assert "reattempt failed" not in caplog.text
    assert first["rows_retried"] == 5
    assert await stage.written(stage.refused) == REFUSED
    await stage.check_the_rest_of_the_batch()
    b_join = await stage.vlan_of(stage.b_join)
    assert sorted(stage.drives, key=str) == sorted(
        [
            ("remove_from_vlan", "0/0/2", 200),
            ("remove_from_vlan", "0/0/3", B_VLAN),
            ("add_to_vlan", "0/0/4", b_join),
            ("delete_vlan", None, 200),
            ("delete_vlan", None, B_VLAN),
            ("delete_vlan", None, C_VLAN),
        ],
        key=str,
    )


@pytest.mark.parametrize("save", SAVES)
async def test_a_save_that_wrote_the_row_after_the_refusal_is_not_overwritten(stage, save):
    await stage.seed_refused_join()
    await tick_overtaken_by(stage, SAVES[save])


async def test_a_failure_committed_while_the_record_waits_on_the_row_lock_stays(stage):
    await stage.seed_refused_join()
    theirs = ("FAILED", "ACTIVE", 9, "add_to_vlan failed: theirs", None, NIL)
    writers = []

    async def _commit_once_waited_on(writer) -> None:
        try:
            async with asyncio.timeout(4):
                while not await stage.waited_on():
                    await asyncio.sleep(0.02)
            await writer.commit()
        finally:
            await writer.close()

    async def _uncommitted_failure(_reservation_id, _refusal):
        writer = stage.sessions()
        await writer.execute(
            update(L2PortAssignment)
            .where(L2PortAssignment.id == stage.refused)
            .values(attempts=theirs[2], last_error=theirs[3])
        )
        writers.append(asyncio.create_task(_commit_once_waited_on(writer)))

    with after_each_pick(_uncommitted_failure):
        await stage.tick((stage.s1, P1))
    (writer,) = writers
    await writer  # raises TimeoutError when the tick was never seen waiting
    assert await stage.written(stage.refused) == theirs
