"""Postgres-live proof of migration 0037 (DYN-CTX-7): the cases of _recipe_run_rows.py on
PostgreSQL 16, forward, back, and forward again, more rows than one batch, and that it takes no
table lock: another session writes a run while the migration's transaction is open.

Used ledger (issue #819, docs/specs/TESTING.md): every test runs in a scratch schema of its own
(`scratch_schema`), whose tables are built from the models and which also holds the runs of a
driver that is no recipe, asserted unchanged.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.database import Base
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests import _recipe_run_rows as recipe_runs

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def stage():
    async with scratch_schema(PG_DSN, Base.metadata, "recipe_runs") as schema:
        engine = create_async_engine(
            PG_DSN,
            connect_args={"server_settings": {"search_path": schema, "lock_timeout": "500ms"}},
        )
        try:
            await assert_connected_schema(engine, schema)
            yield recipe_runs.Stage(async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()


async def test_every_shape_of_run(stage):
    await recipe_runs.every_shape(stage)


async def test_more_rows_than_one_batch(stage):
    await recipe_runs.more_rows_than_a_batch(stage, recipe_runs.migration.BATCH + 1)


async def test_runs_are_written_while_the_migration_runs(stage):
    await stage.seed()

    def _upgrade(session):
        with Operations.context(MigrationContext.configure(session.connection())):
            recipe_runs.migration.upgrade()

    async with stage.sessions() as migrating:
        await migrating.run_sync(_upgrade)
        async with stage.sessions() as other:
            written = await other.execute(
                text("UPDATE execution_runs SET duration_ms = 1 WHERE driver_id = :switch"),
                {"switch": recipe_runs.SWITCH},
            )
            assert written.rowcount == 4
            await other.commit()
        await migrating.rollback()
