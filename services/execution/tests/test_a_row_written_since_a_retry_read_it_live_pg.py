"""Postgres-live proof that a retry pass never writes its judgment on a wiring row written since
it read the row (WIRE-CLAIM-12, issue #2577), on each layer.

Proven with the real functions on PostgreSQL 16, the retry and the saves on an engine each:

  - a retry tick whose read of the fork is followed by newer saves, whose failed build leaves
    the row with the very values it had: it stays a build, and is built once the switch answers;
  - the settle and the save's failure in both orders, the second party seen waiting on the row's
    lock: the row ends as the save's build whichever was first;
  - migration 0038 on tables that hold rows: each starts at 0, the first write raises it, and
    the downgrade takes the column away.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema of its
own, whose tables are built from the models and which also holds another reservation's rows (a
member, and a removal at the attempts cap that no pass selects), asserted unchanged.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.database import Base
from app.services.l1_assignment_service import park_stale_l1_build, record_l1_failed
from app.services.l2_membership_service import park_stale_l2_build, record_l2_failed
from app.services.route_service import park_stale_route_build, record_route_failed
from app.services.wiring_claim import WiringRowClaims, settle_guard
from app.services.wiring_settle import SETTLE_MODELS
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._migration_module import load_migration
from tests._older_fork_stage import BUILD, LAYERS, A, B, LayerStage
from tests._one_pass_stage import RETRY
from tests._two_connections import (
    engine_on,
    one_after_the_other,
    rows_of_reservation,
    seed_foreign,
)

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def schema():
    async with scratch_schema(PG_DSN, Base.metadata, "row_revision") as name:
        yield name


@pytest.fixture
async def makers(schema):
    """A session maker of each pass, on an engine of its own."""
    engines = [engine_on(PG_DSN, schema) for _ in range(2)]
    try:
        await assert_connected_schema(engines[0], schema)
        both = [async_sessionmaker(e, expire_on_commit=False) for e in engines]
        foreign = await seed_foreign(both[0])
        before = await rows_of_reservation(both[0], foreign)
        yield both
        assert await rows_of_reservation(both[0], foreign) == before
    finally:
        for engine in engines:
            await engine.dispose()


@pytest.fixture(params=LAYERS)
async def stage(makers, request):
    staged = LayerStage(makers[0], request.param)
    staged.maker_of[RETRY] = makers[1]
    return staged


@pytest.mark.parametrize("saves", [(True,), (False, True)], ids=["kept", "dropped_and_put_back"])
async def test_a_build_a_newer_save_still_wants_stays_a_build(stage, saves):
    with stage.switches():
        row = await stage.two_failed_builds()
        before = await stage.read(row)
        await stage.retry_beside(*saves)
        after = await stage.read(row)
        assert (after.status, after.intended) == ("FAILED", "ACTIVE")
        if saves == (False, True):
            assert stage.values(after) == stage.values(before)
        stage.answers = {}
        await stage.retry()
        (built,) = await stage.live()
        assert (built.id, built.status) == (row, "ACTIVE")
        assert stage.builds() == [BUILD[stage.layer]]


def _settle(row):
    """The retry's settle of a build its fork does not ask for."""
    park = {
        "l1_connection_assignments": park_stale_l1_build,
        "l2_port_assignments": park_stale_l2_build,
        "route_assignments": park_stale_route_build,
    }[row.__tablename__]

    async def _run(db):
        async with settle_guard(db, row, WiringRowClaims()) as writable:
            if writable:
                await park(db, row.id, "its intent is gone")
        return writable

    return _run


def _fail(stage, row):
    """The newer save's failure, written by key."""

    async def _run(db):
        if stage.layer == "l1":
            args = (db, stage.a, stage.s1, A, B, 1, "refused again")
            return await record_l1_failed(*args, intended="ACTIVE")
        if stage.layer == "l2":
            args = (db, stage.a, row.vlan_assignment_id, stage.s1, A, 1, "refused again")
            return await record_l2_failed(*args, intended="ACTIVE")
        args = (db, stage.a, stage.s1, row.routes, 1, "refused again")
        return await record_route_failed(*args, intended="ACTIVE")

    return _run


@pytest.mark.parametrize("first", ["the_settle", "the_failure"])
async def test_the_save_s_failure_stands_in_both_orders(makers, schema, stage, first):
    with stage.switches():
        row = await stage.read(await stage.two_failed_builds())
    parties = (_settle(row), _fail(stage, row))
    if first == "the_settle":
        settled, _written = await one_after_the_other(PG_DSN, makers[0], schema, *parties)
    else:
        _written, settled = await one_after_the_other(PG_DSN, makers[0], schema, *parties[::-1])
    assert settled == (first == "the_settle")
    after = await stage.read(row.id)
    assert (after.status, after.intended, after.last_error) == ("FAILED", "ACTIVE", "refused again")


async def test_the_migration_adds_the_number_to_rows_that_are_there(makers):
    migration = load_migration("0038_wiring_rows_count_their_writes")

    async def _run(step):
        async with makers[0]() as s:

            def _migrate(session):
                with Operations.context(MigrationContext.configure(session.connection())):
                    step()

            await s.run_sync(_migrate)
            await s.commit()

    async def _numbers() -> list[int]:
        async with makers[0]() as s:
            return list(await s.scalars(text("SELECT revision FROM l2_port_assignments")))

    await _run(migration.downgrade)
    async with makers[0]() as s:
        for model in SETTLE_MODELS.values():
            columns = await s.scalars(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = :name"
                ),
                {"name": model.__tablename__},
            )
            assert "revision" not in columns.all()
    await _run(migration.upgrade)
    assert await _numbers() == [0, 0]
    async with makers[0]() as s:
        await s.execute(update(SETTLE_MODELS["l2"]).values(status="FAILED"))
        assert list(await s.scalars(text("SELECT revision FROM l2_port_assignments"))) == [1, 1]
        await s.rollback()
