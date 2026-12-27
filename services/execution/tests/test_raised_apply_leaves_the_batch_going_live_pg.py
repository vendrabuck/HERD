"""Postgres-live proof that an exception raised while the L2 retry applies one reservation
stops that reservation alone (issue #2232, WIRE-RETRY-26).

The staged batch of _raised_apply_stage.py on PostgreSQL 16, through the real retry tick and
manual retry. For `lost_rounds` a second writer, on a connection of its own, commits a move
of the row that raises after each round's read, so the join's compare-and-swap loses three
real rounds and the real LiveRowWriteRefused is raised. For `undo_error` a second writer
commits the release of the allocation before the join's guard, and the undo's first read is
made to raise a database error.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema of
its own, created and committed for the test and dropped after, whose tables are built from
the models, so the ticks here never meet the gate's execution schema. The schema holds
another reservation's rows, asserted unchanged after every test: an ACTIVE allocation with an
ACTIVE member on S1, and an allocation with a FAILED row another pass holds a live claim on.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services.ledger_live_key import LiveRowWriteRefused
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._raised_apply_stage import (
    A2_VLAN,
    B2_VLAN,
    FAULTS,
    P1,
    V_VLAN,
    RaisedApplyStage,
)

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


EXECUTION_SCHEMA = "execution"
RAISES = {"lost_rounds": LiveRowWriteRefused, "undo_error": OperationalError}


def _engine(schema: str):
    settings = {"search_path": schema, "lock_timeout": "5s", "application_name": schema}
    return create_async_engine(PG_DSN, connect_args={"server_settings": settings})


class _LiveStage(RaisedApplyStage):
    async def seed_foreign(self) -> None:
        """Reservation E, whose rows no pass here may change."""
        self.e = str(uuid.uuid4())
        near = await self.allocation(self.e, 103, self.s1)
        await self.failed_row(
            self.e, self.s1, "0/9/1", "ACTIVE", near, status="ACTIVE", attempts=0, last_error=None
        )
        far = await self.allocation(self.e, 104, self.s2)
        held_until = datetime.now(timezone.utc) + timedelta(hours=1)
        await self.failed_row(self.e, self.s2, "0/9/2", "RELEASED", far, claimed_until=held_until)
        self.foreign_before = await self.foreign()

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
    name = f"ledger_raised_{uuid.uuid4().hex[:12]}"
    async with execution.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{name}"'))
    engine = _engine(name)
    try:
        await assert_connected_schema(engine, name)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        live = _LiveStage(async_sessionmaker(engine, expire_on_commit=False))
        await live.seed_foreign()
        await live.seed_batch()
        yield live
        assert len(live.foreign_before) == 4
        assert await live.foreign() == live.foreign_before
    finally:
        await engine.dispose()
        async with execution.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))
        await execution.dispose()


@pytest.mark.parametrize("fault", FAULTS)
async def test_a_tick_applies_the_other_reservations_past_a_raised_apply(stage, fault):
    with stage.raising(fault):
        stats = await stage.tick(*stage.wired)
    await stage.check_the_row_that_raised(fault)
    await stage.check_a_s_other_rows()
    await stage.check_the_rest_of_the_batch()
    assert (stats["rows_due"], stats["rows_retried"], stats["superseded"]) == (6, 6, 2)
    assert stats["skipped_error"] == {"lost_rounds": 2, "undo_error": 1}[fault]


@pytest.mark.parametrize("fault", FAULTS)
async def test_a_manual_retry_raises_with_the_superseded_allocation_released(stage, fault):
    with stage.raising(fault), pytest.raises(RAISES[fault]):
        await stage.manual_retry(*stage.wired)
    await stage.check_the_row_that_raised(fault)
    await stage.check_a_s_other_rows()
    assert await stage.va_status(stage.va_c) == "ACTIVE"


@pytest.mark.parametrize("channel", ["tick", "manual"])
@pytest.mark.parametrize("freeze", [False, True], ids=["live", "frozen"])
@pytest.mark.parametrize("names", ["released", "none"])
async def test_a_join_that_could_not_be_recorded_keeps_its_number(stage, names, freeze, channel):
    await stage.seed_landed_join(names)
    with stage.unrecorded_join(freeze=freeze):
        if channel == "tick":
            await stage.tick(*stage.wired)
        else:
            with pytest.raises(OperationalError):
                await stage.manual_retry(*stage.wired)
    await stage.check_the_landed_join_keeps_its_number()


async def test_two_raised_applies_and_two_components_keep_every_number_a_join_may_be_on(stage):
    await stage.seed_landed_join("none")
    await stage.seed_second_component()
    await stage.seed_second_raising_reservation()
    with stage.unrecorded_join(also=(stage.b,)):
        stats = await stage.tick(*stage.wired, (stage.s2, P1))
    assert stats["superseded"] == 4
    await stage.check_kept((stage.va_v, V_VLAN), (stage.va_a2, A2_VLAN), (stage.va_b2, B2_VLAN))
    assert await stage.va_status(stage.va_c) == "RELEASED"
