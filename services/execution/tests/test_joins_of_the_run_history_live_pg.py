"""Postgres-live proof of migration 0036 (WIRE-LEDGER-23): the cases of _run_history_rows.py
on PostgreSQL 16, where the run's arguments are read with its JSON operators, then the real
retry on the rows written; and the migration's lock, which a writer of a membership waits for.

Used ledger (issue #819, docs/specs/TESTING.md): every test runs in a scratch schema of its
own (`scratch_schema`), whose tables are built from the models and which also holds a frozen
reservation's rows of every status, with their runs, asserted unchanged.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import uuid

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests import _run_history_rows as history

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


class _LiveStage(history.RunHistoryStage):
    """Beside `foreign`, a reservation with a row of every status, each port joined by a run."""

    async def seed_foreign(self) -> None:
        self.foreign, named = str(uuid.uuid4()), uuid.uuid4()
        states = (("ACTIVE", "ACTIVE"), ("FAILED", "RELEASED"), ("RELEASED", "RELEASED"))
        async with self.sessions() as s:
            for i, (status, intended) in enumerate(states):
                s.add(
                    L2PortAssignment(
                        reservation_id=uuid.UUID(self.foreign),
                        vlan_assignment_id=named,
                        switch_device_id=uuid.uuid4(),
                        port=f"0/8/{i}",
                        status=status,
                        intended=intended,
                        attempts=1_000_000,
                    )
                )
            await s.commit()
        self.before = await self.foreign_rows()

    async def foreign_rows(self) -> list[tuple]:
        async with self.sessions() as s:
            rows = await s.execute(
                select(*L2PortAssignment.__table__.c)
                .where(L2PortAssignment.reservation_id == uuid.UUID(self.foreign))
                .order_by(L2PortAssignment.id)
            )
            return [tuple(map(str, r)) for r in rows]

    async def written(self) -> list[tuple]:
        return [row for row in await super().written() if not row[0].startswith("0/8/")]


@pytest.fixture
async def stage():
    async with scratch_schema(PG_DSN, Base.metadata, "run_history") as schema:
        engine = create_async_engine(
            PG_DSN,
            connect_args={"server_settings": {"search_path": schema, "lock_timeout": "500ms"}},
        )
        try:
            await assert_connected_schema(engine, schema)
            live = _LiveStage(async_sessionmaker(engine, expire_on_commit=False))
            await live.seed_foreign()
            yield live
            assert await live.foreign_rows() == live.before
        finally:
            await engine.dispose()


@pytest.mark.parametrize("case", history.TAKEN_UP)
async def test_which_ports_get_a_row(stage, case):
    await history.taken_up(stage, case)


@pytest.mark.parametrize(
    ("since", "removed"),
    [(True, False), (False, False), (False, True)],
    ids=["after_the_join", "before_it", "before_it_and_removed_since"],
)
async def test_a_port_whose_row_an_admin_settled_is_out_of_the_number(stage, since, removed):
    await history.a_row_settled_by_hand(stage, since=since, removed=removed)


@pytest.mark.parametrize("case", list(history.ANOTHERS))
async def test_which_rows_of_another_reservation_hold_the_port(stage, case):
    await history.a_row_of_another_reservation(stage, case)


async def test_a_port_a_row_names_is_left_as_it_is(stage):
    await history.a_port_a_row_names_is_left(stage)


@pytest.mark.parametrize("released", [False, True], ids=["active", "released"])
@pytest.mark.parametrize("ended", [False, True], ids=["live", "ended"])
async def test_the_row_joins_or_removes(stage, ended, released):
    await history.the_direction(stage, ended=ended, released=released)


@pytest.mark.parametrize("ended", [False, True], ids=["live", "ended"])
async def test_the_retry_finishes_the_rows(stage, ended):
    await history.the_retry_finishes_the_rows(stage, ended=ended)


@pytest.mark.parametrize("case", history.NAMED)
async def test_the_allocation_named_is_one_that_reaches_the_switch(stage, case):
    await history.the_allocation_named(stage, case)


@pytest.mark.parametrize("same", [False, True], ids=["another", "the_newest"])
async def test_a_pending_join_on_a_released_allocation_does_not_hide_the_port(stage, same):
    await history.a_pending_join_that_holds_nothing(stage, same=same)


@pytest.mark.parametrize("nil", [False, True], ids=["none_before", "one_before"])
async def test_a_port_owing_two_removals_keeps_one_pending_join(stage, nil):
    await history.one_pending_join_is_left(stage, nil=nil)


@pytest.mark.parametrize(
    "row", [{"status": "ACTIVE"}, {"status": "FAILED", "intended": "RELEASED"}], ids=["in", "owed"]
)
async def test_a_row_on_no_allocation_becomes_the_pending_join(stage, row):
    await history.a_row_on_no_allocation(stage, **row)


async def test_an_ended_reservation_gets_no_pending_join(stage):
    await history.an_ended_reservation_gets_no_join(stage)


@pytest.mark.parametrize("pinned", [False, True], ids=["retryable", "pinned"])
async def test_a_pending_join_of_an_ended_reservation_owes_its_removal(stage, pinned):
    await history.a_pending_join_of_an_ended_reservation(stage, pinned=pinned)


@pytest.mark.parametrize("claimed", [True, False], ids=["claim_live", "claim_over"])
async def test_a_join_on_no_allocation_is_settled_after_the_upgrade_and_the_end(stage, claimed):
    await history.a_claimed_join_on_no_allocation(stage, claimed=claimed)


async def test_a_claimed_join_of_a_live_reservation_is_joined_after_the_upgrade(stage):
    await history.a_claimed_join_of_a_live_reservation(stage)


async def test_no_membership_is_written_while_the_migration_runs(stage):
    """The ledger is read, and a write waits (here: until its lock timeout)."""

    def _upgrade(session):
        with Operations.context(MigrationContext.configure(session.connection())):
            history.migration.upgrade()

    async with stage.sessions() as migrating:
        await migrating.run_sync(_upgrade)
        async with stage.sessions() as other:
            assert await other.scalar(text("SELECT count(*) FROM l2_port_assignments")) == 3
            with pytest.raises(DBAPIError, match="lock timeout"):
                await other.execute(text("UPDATE l2_port_assignments SET attempts = attempts"))
        await migrating.rollback()
