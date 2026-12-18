"""Postgres-live proof that one L1 key and one L2 key hold at most one live row (issue
#2029, WIRE-LEDGER-3, WIRE-LEDGER-19, WIRE-LEDGER-21).

Invariant: a row that is not RELEASED is the only such row of its key, and PostgreSQL is
the arbiter of it: on L1 `uq_l1_live_per_res_switch_pair` over (reservation, switch,
canonical port pair), on L2 `uq_l2_live_per_res_switch_port_vlan` over (reservation,
switch, port, allocation). Here:

  - the execution schema the gate migrated holds both indexes with their exact
    definitions, beside the ACTIVE-only indexes, which stay;
  - each index refuses a second live row of a key, in every pair of live statuses, with
    SQLSTATE 23505, and takes a RELEASED row beside a live one; an L2 port takes one
    live row on each of two allocations;
  - each insert branch of both ledgers losing its insert to another writer's live row of
    the key (tests/_ledger_live_key_races.py), on two sessions, the loser held at its
    commit until the winner commits: PostgreSQL refuses the loser's insert, the loser
    rolls back and writes on the winner's row, and the key ends with one live row in the
    state the serial order leaves; the same pairs run serially end the same;
  - the READ COMMITTED double insert WIRE-LEDGER-19 states, on both ledgers: two failure
    writes by key wait in their FOR UPDATE reads on a row that another connection then
    releases, both read no row, and both insert; the second insert is refused, retried,
    and written on the first's row, so the key ends with one FAILED row holding both
    failures' attempts;
  - migration 0030 under a writer that holds a row of a duplicated key FOR UPDATE: the
    upgrade waits on its table lock, plain reads go on meanwhile, and once the writer
    commits the upgrade settles the key with the writer's change counted;
  - migration 0030 on a schema seeded with every layout of
    tests/_ledger_live_key_fold_cases.py: the upgrade settles each key, run twice; the
    rows it must leave are byte-identical in their row text; both indexes are built and
    refuse a second live row with 23505; the downgrade drops only them, keeps every row,
    and a second upgrade changes nothing.

Used ledger (issue #819 and docs/specs/TESTING.md): every test but the first runs in a
scratch schema of its own, created and committed for the test and dropped after, whose
ledger tables are built from the models (the migration tests then drop the two indexes,
the ledgers as they stood before #2029). In the gate's `_gate-pg-live-tests` phase the
suite writes nothing to the gate's execution schema: its only statements there are the
catalog read of the first test, the scratch schemas' CREATE and DROP, and the schema
check. Each scratch schema holds, beside the key a test writes, rows of other keys (an
other reservation on the same switch and pair or port, the same reservation on another
switch), which are asserted unchanged.

The overlap is staged by events and a bounded poll, never by timing
(docs/specs/TESTING.md, issue #1473). Connections set search_path to their schema and a
5 s lock_timeout.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import patch

import asyncpg
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.vlan_assignment import VlanAssignment
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests import _ledger_live_key_fold_cases as fold
from tests import _ledger_live_key_races as races
from tests._ledger_live_key_index import drop_live_key_indexes

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


EXECUTION_SCHEMA = "execution"
LOCK_TIMEOUT = "5s"
COORDINATION_TIMEOUT = 4
MODELS = {"l1": L1ConnectionAssignment, "l2": L2PortAssignment}
TABLES = [
    L1ConnectionAssignment.__table__,
    L2PortAssignment.__table__,
    VlanAssignment.__table__,
    ReservationWiringState.__table__,
]
INDEX_DEFS = {
    "uq_l1_active_per_switch_pair": (
        "CREATE UNIQUE INDEX uq_l1_active_per_switch_pair ON {schema}.l1_connection_assignments "
        "USING btree (switch_device_id, port_a, port_b) WHERE ((status)::text = 'ACTIVE'::text)"
    ),
    "uq_l1_live_per_res_switch_pair": (
        "CREATE UNIQUE INDEX uq_l1_live_per_res_switch_pair ON "
        "{schema}.l1_connection_assignments USING btree "
        "(reservation_id, switch_device_id, port_a, port_b) "
        "WHERE ((status)::text <> 'RELEASED'::text)"
    ),
    "uq_l2_active_per_switch_port_vlan": (
        "CREATE UNIQUE INDEX uq_l2_active_per_switch_port_vlan ON {schema}.l2_port_assignments "
        "USING btree (switch_device_id, port, vlan_assignment_id) "
        "WHERE ((status)::text = 'ACTIVE'::text)"
    ),
    "uq_l2_live_per_res_switch_port_vlan": (
        "CREATE UNIQUE INDEX uq_l2_live_per_res_switch_port_vlan ON "
        "{schema}.l2_port_assignments USING btree "
        "(reservation_id, switch_device_id, port, vlan_assignment_id) "
        "WHERE ((status)::text <> 'RELEASED'::text)"
    ),
}
BEFORE_2029 = {"uq_l1_active_per_switch_pair", "uq_l2_active_per_switch_port_vlan"}


def _engine(schema: str, application_name: str | None = None):
    settings = {"search_path": schema, "lock_timeout": LOCK_TIMEOUT}
    if application_name is not None:
        settings["application_name"] = application_name
    return create_async_engine(PG_DSN, connect_args={"server_settings": settings})


class _Scratch:
    """A scratch schema, its engines, and the helpers a test writes and reads with."""

    def __init__(self, name: str, engine):
        self.name = name
        self.engine = engine
        self.sf = async_sessionmaker(engine, expire_on_commit=False)
        self._engines: list = []

    def tagged(self):
        """A session factory whose backend carries its own application_name."""
        app = f"herd-test-2029-{uuid.uuid4().hex[:10]}"
        engine = _engine(self.name, app)
        self._engines.append(engine)
        return async_sessionmaker(engine, expire_on_commit=False), app

    async def key(self, layer: str) -> races.Key:
        key = races.Key(layer)
        await key.allocation(self.sf)
        return key

    async def insert(self, key: races.Key, status, intended=None, va=None, res=None, sw=None):
        cols = {"reservation_id": res or key.res, "switch_device_id": sw or key.sw}
        if key.layer == "l1":
            cols |= {"port_a": races.CA, "port_b": races.CB}
        else:
            cols |= {"port": races.PORT, "vlan_assignment_id": va or key.va}
        async with self.sf() as s:
            row = MODELS[key.layer](
                status=status,
                intended=intended or ("RELEASED" if status == "RELEASED" else "ACTIVE"),
                attempts=1 if status == "FAILED" else 0,
                last_error="seeded" if status == "FAILED" else None,
                **cols,
            )
            s.add(row)
            await s.commit()
            return row.id

    async def rows(self, key: races.Key, res=None, sw=None) -> list[tuple]:
        model = MODELS[key.layer]
        where = [
            model.reservation_id == (res or key.res),
            model.switch_device_id == (sw or key.sw),
        ]
        if key.layer == "l2" and res is None and sw is None:
            where.append(model.vlan_assignment_id == key.va)
        async with self.sf() as s:
            found = (await s.execute(select(model).where(*where).order_by(model.id))).scalars()
            return [(r.id, r.status, r.intended, r.attempts, r.last_error) for r in found]

    async def live(self, key: races.Key) -> list[tuple]:
        return [r for r in await self.rows(key) if r[1] != "RELEASED"]

    async def seed_foreign(self, key: races.Key) -> dict:
        """A FAILED and a RELEASED row of another reservation on the key's switch and
        pair or port, and of the key's reservation on another switch; answer their
        keys' rows."""
        other = [(uuid.uuid4(), key.sw), (key.res, uuid.uuid4())]
        for res, sw in other:
            va = None
            if key.layer == "l2":
                foreign = races.Key("l2", res=res, sw=sw)
                await foreign.allocation(self.sf)
                va = foreign.va
            for status in ("FAILED", "RELEASED"):
                await self.insert(key, status, intended="RELEASED", va=va, res=res, sw=sw)
        return {(res, sw): await self.rows(key, res, sw) for res, sw in other}

    async def foreign_unchanged(self, key: races.Key, before: dict) -> bool:
        return {k: await self.rows(key, *k) for k in before} == before

    async def dispose(self):
        for engine in self._engines:
            await engine.dispose()
        await self.engine.dispose()


@pytest.fixture
async def scratch():
    """A scratch schema with the ledgers the models build, both indexes included."""
    execution = _engine(EXECUTION_SCHEMA)
    await assert_connected_schema(execution, EXECUTION_SCHEMA)
    name = f"ledger_2029_{uuid.uuid4().hex[:12]}"
    async with execution.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{name}"'))
    led = _Scratch(name, _engine(name))
    try:
        await assert_connected_schema(led.engine, name)
        async with led.engine.begin() as conn:
            await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=TABLES))
        yield led
    finally:
        await led.dispose()
        async with execution.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))
        async with execution.connect() as conn:
            left = (
                await conn.execute(
                    text("SELECT count(*) FROM information_schema.schemata WHERE schema_name = :s"),
                    {"s": name},
                )
            ).scalar_one()
        await execution.dispose()
        assert left == 0


async def _unique_indexes(engine, schema: str) -> dict[str, str]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = :s "
                "AND tablename IN ('l1_connection_assignments', 'l2_port_assignments') "
                "AND indexname LIKE 'uq%'"
            ),
            {"s": schema},
        )
        return {r[0]: r[1] for r in rows.all()}


def _sqlstate(exc: IntegrityError) -> str | None:
    cause = exc.orig.__cause__ if exc.orig is not None else None
    return getattr(cause, "sqlstate", None) if isinstance(cause, asyncpg.PostgresError) else None


# --- the indexes ----------------------------------------------------------------------


async def test_the_execution_schema_holds_one_live_row_per_l1_and_l2_key():
    """The gate's execution schema, migrated to head (or built by create_all): both
    indexes with their exact definitions, beside the ACTIVE-only ones."""
    engine = _engine(EXECUTION_SCHEMA)
    try:
        await assert_connected_schema(engine, EXECUTION_SCHEMA)
        indexes = await _unique_indexes(engine, EXECUTION_SCHEMA)
    finally:
        await engine.dispose()
    assert indexes == {
        name: definition.format(schema=EXECUTION_SCHEMA) for name, definition in INDEX_DEFS.items()
    }


LIVE = [("ACTIVE", "ACTIVE"), ("FAILED", "ACTIVE"), ("FAILED", "RELEASED")]


@pytest.mark.parametrize("layer", races.LAYERS)
@pytest.mark.parametrize("first", LIVE, ids=lambda p: "-".join(p))
@pytest.mark.parametrize("second", LIVE, ids=lambda p: "-".join(p))
async def test_the_index_refuses_a_second_live_row_with_sqlstate_23505(
    scratch, layer, first, second
):
    key = await scratch.key(layer)
    foreign = await scratch.seed_foreign(key)
    await scratch.insert(key, *first)
    with pytest.raises(IntegrityError) as refused:
        await scratch.insert(key, *second)
    assert _sqlstate(refused.value) == "23505"
    assert len(await scratch.live(key)) == 1
    assert await scratch.foreign_unchanged(key, foreign)


@pytest.mark.parametrize("layer", races.LAYERS)
@pytest.mark.parametrize("live", LIVE, ids=lambda p: "-".join(p))
async def test_the_index_takes_a_released_row_beside_a_live_one(scratch, layer, live):
    key = await scratch.key(layer)
    await scratch.insert(key, "RELEASED")
    await scratch.insert(key, *live)
    await scratch.insert(key, "RELEASED")
    assert len(await scratch.rows(key)) == 3 and len(await scratch.live(key)) == 1


async def test_an_l2_port_takes_one_live_row_on_each_of_two_allocations(scratch):
    """The owner's decision on #2029: the allocation is part of the L2 key."""
    key = await scratch.key("l2")
    other = races.Key("l2", res=key.res, sw=key.sw)
    await other.allocation(scratch.sf)
    await scratch.insert(key, "FAILED", intended="RELEASED")
    await scratch.insert(key, "ACTIVE", va=other.va)
    rows = await scratch.rows(key, key.res, key.sw)
    assert sorted(r[1] for r in rows) == ["ACTIVE", "FAILED"]


# --- each insert branch losing to another writer, both orders ---------------------------


@pytest.mark.parametrize("pair", races.PAIRS, ids=[races.pair_id(p) for p in races.PAIRS])
async def test_an_insert_that_loses_to_another_writers_row_writes_through_its_update_branch(
    scratch, pair
):
    layer, loser, winner = pair
    key = await scratch.key(layer)
    foreign = await scratch.seed_foreign(key)
    row, inserts = await races.race(scratch.sf, key, loser, winner)
    live = await scratch.live(key)
    assert len(live) == 1, live
    assert len(await scratch.rows(key)) == 1, "nothing was inserted beside the winner"
    assert live[0][1:] == races.SERIAL[layer][(loser, winner)]
    assert row is not None and row.id == live[0][0]
    assert inserts == [False], "the loser's one insert was refused by PostgreSQL"
    assert await scratch.foreign_unchanged(key, foreign)


@pytest.mark.parametrize("pair", races.PAIRS, ids=[races.pair_id(p) for p in races.PAIRS])
async def test_the_same_writers_run_serially_end_as_the_serial_order(scratch, pair):
    """No race: the winner commits, then the loser runs; issue #2029 changes nothing."""
    layer, loser, winner = pair
    key = await scratch.key(layer)
    foreign = await scratch.seed_foreign(key)
    row = await races.serial(scratch.sf, key, loser, winner)
    live = await scratch.live(key)
    assert len(live) == 1 and len(await scratch.rows(key)) == 1, live
    assert live[0][1:] == races.SERIAL[layer][(loser, winner)]
    assert row is not None and row.id == live[0][0]
    assert await scratch.foreign_unchanged(key, foreign)


# --- WIRE-LEDGER-19: two failure writes that waited on one released row -----------------


async def _seen_waiting(engine, app: str) -> bool:
    for _ in range(int(COORDINATION_TIMEOUT / 0.02)):
        async with engine.connect() as conn:
            waiting = (
                await conn.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                        "AND datname = current_database() AND application_name = :app"
                    ),
                    {"app": app},
                )
            ).scalar_one()
        if waiting:
            return True
        await asyncio.sleep(0.02)
    return False


@pytest.mark.parametrize("layer", races.LAYERS)
@pytest.mark.parametrize("intended", ["RELEASED", "ACTIVE"])
async def test_two_failure_writes_that_waited_on_a_released_row_end_with_one_failed_row(
    scratch, layer, intended
):
    """Both failure writes read the key FOR UPDATE while another connection holds its one
    row; the holder releases the row and commits; READ COMMITTED re-checks the released
    row, so both reads find no live row and both insert. Before #2029 the key was left
    with two FAILED rows (WIRE-LEDGER-19); now PostgreSQL refuses the second insert and
    its writer writes its failure on the first's row, which holds both writers'
    attempts and the second's reason."""
    key = await scratch.key(layer)
    foreign = await scratch.seed_foreign(key)
    row_id = await scratch.insert(key, "ACTIVE")
    writers = [scratch.tagged(), scratch.tagged()]
    inserts: dict[str, list[bool]] = {app: [] for _sf, app in writers}
    sessions: dict = {}
    service = races.SERVICES[layer]
    real_insert = service.insert_live_row

    async def recorded_insert(db, row, what):
        committed = await real_insert(db, row, what)
        inserts[sessions[id(db)]].append(committed)
        return committed

    async def write(sf, app, attempts):
        async with sf() as s:
            sessions[id(s)] = app
            return await key.failure(s, intended, attempts, app)

    table = MODELS[layer].__tablename__
    holder = await scratch.engine.connect()
    try:
        await holder.begin()
        await holder.execute(
            text(
                f"UPDATE {table} SET status = 'RELEASED', intended = 'RELEASED', "
                "released_at = now() WHERE id = :id"
            ),
            {"id": row_id},
        )
        with patch.object(service, "insert_live_row", new=recorded_insert):
            tasks = [
                asyncio.ensure_future(write(sf, app, attempts))
                for (sf, app), attempts in zip(writers, (3, 4), strict=True)
            ]
            waited = [await _seen_waiting(scratch.engine, app) for _sf, app in writers]
            await holder.commit()
            rows = await asyncio.wait_for(asyncio.gather(*tasks), COORDINATION_TIMEOUT * 2)
    finally:
        await holder.close()
    assert waited == [True, True], "both failure writes waited on the held row"
    live = await scratch.live(key)
    assert len(live) == 1, live
    assert {r.id for r in rows} == {live[0][0]}
    # One writer inserted; the other's insert was refused and it wrote on that row.
    assert sorted(map(tuple, inserts.values())) == [(False,), (True,)]
    (second,) = [app for app, got in inserts.items() if got == [False]]
    assert live[0][1:] == ("FAILED", intended, 7, second)
    assert await scratch.foreign_unchanged(key, foreign)


# --- migration 0030 -------------------------------------------------------------------


def _run(sync_conn, step) -> None:
    with Operations.context(MigrationContext.configure(sync_conn)):
        step()


async def _migration_waits_on_its_table_lock(engine, app: str, table: str) -> bool:
    """The connection tagged `app` is seen waiting for the EXCLUSIVE lock of the scratch
    schema's `table`, the table lock and nothing else."""
    for _ in range(int(COORDINATION_TIMEOUT / 0.02)):
        async with engine.connect() as conn:
            waits = (
                await conn.execute(
                    text(
                        "SELECT l.locktype, l.mode, l.relation = CAST(:t AS regclass) "
                        "FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
                        "WHERE a.application_name = :app AND NOT l.granted"
                    ),
                    {"app": app, "t": table},
                )
            ).all()
        if waits:
            return [tuple(w) for w in waits] == [("relation", "ExclusiveLock", True)]
        await asyncio.sleep(0.02)
    return False


@pytest.mark.parametrize("layer", races.LAYERS)
async def test_migration_0030_waits_for_a_writer_holding_a_row_of_a_duplicated_key(scratch, layer):
    """A writer holds a pending removal of a duplicated key FOR UPDATE when the upgrade
    starts. The upgrade waits for it on its table lock, never taking the table first and
    then waiting on the row; plain reads go on while it waits; the writer's UPDATE of
    its row is granted and commits; then the upgrade settles the key, the writer's
    attempts counted on the kept row."""
    await drop_live_key_indexes(scratch.engine)
    key = await scratch.key(layer)
    foreign = await scratch.seed_foreign(key)
    active = await scratch.insert(key, "ACTIVE")
    removal = await scratch.insert(key, "FAILED", intended="RELEASED")
    table = MODELS[layer].__tablename__
    app = f"herd-test-2029-migration-{uuid.uuid4().hex[:8]}"
    migrator = _engine(scratch.name, app)

    async def upgrade():
        async with migrator.begin() as conn:
            await conn.run_sync(_run, fold.migration.upgrade)

    writer = await scratch.engine.connect()
    try:
        await writer.begin()
        await writer.execute(
            text(f"SELECT id FROM {table} WHERE id = :id FOR UPDATE"), {"id": removal}
        )
        task = asyncio.ensure_future(upgrade())
        waited = await _migration_waits_on_its_table_lock(scratch.engine, app, table)
        async with scratch.engine.connect() as reader:
            read = (await reader.execute(text(f"SELECT count(*) FROM {table}"))).scalar()
        await writer.execute(
            text(f"UPDATE {table} SET attempts = 9 WHERE id = :id"), {"id": removal}
        )
        await writer.commit()
        await asyncio.wait_for(task, COORDINATION_TIMEOUT * 2)
    finally:
        await writer.close()
        await migrator.dispose()
    assert waited, "the upgrade waited for the writer on its table lock"
    assert read == 6, "plain reads go on while the upgrade waits"
    rows = {r[0]: r[1:] for r in await scratch.rows(key)}
    assert rows[removal] == ("FAILED", "RELEASED", 9, "seeded")
    assert rows[active][:2] == ("RELEASED", "RELEASED")
    assert await scratch.foreign_unchanged(key, foreign)


async def _row_text(engine, ids) -> dict:
    found: dict = {}
    async with engine.connect() as conn:
        for table in ("l1_connection_assignments", "l2_port_assignments"):
            rows = await conn.execute(
                text(f"SELECT id, t::text FROM {table} t WHERE id = ANY(:ids)"),
                {"ids": list(ids)},
            )
            found |= {r[0]: r[1] for r in rows.all()}
    return found


async def test_migration_0030_settles_every_layout_twice_and_round_trips(scratch):
    assert fold.migration._schema is None
    await drop_live_key_indexes(scratch.engine)
    assert set(await _unique_indexes(scratch.engine, scratch.name)) == BEFORE_2029
    async with scratch.engine.begin() as conn:
        ids = await conn.run_sync(fold.seed)
    async with scratch.engine.connect() as conn:
        before = await conn.run_sync(fold.read)
    untouched = [
        rid
        for case, names in ids.items()
        if fold.CASES[case]["kept"] is None
        for rid in names.values()
    ]
    untouched_text = await _row_text(scratch.engine, untouched)
    assert len(untouched_text) == len(untouched)

    settled = None
    for _ in range(2):
        async with scratch.engine.begin() as conn:
            await conn.run_sync(_run, fold.migration.upgrade)
        async with scratch.engine.connect() as conn:
            after = await conn.run_sync(fold.read)
        fold.check(before, after, ids)
        if settled is not None:
            assert after == settled, "a second upgrade changes nothing"
        settled = after
        assert await _row_text(scratch.engine, untouched) == untouched_text
        assert await _unique_indexes(scratch.engine, scratch.name) == {
            name: definition.format(schema=scratch.name) for name, definition in INDEX_DEFS.items()
        }

    for case in ("l1-three-rows", "l2-active-beside-a-pending-removal"):
        model = MODELS[fold.CASES[case]["layer"]]
        with pytest.raises(IntegrityError) as refused:
            async with scratch.sf() as s:
                s.add(model(status="FAILED", intended="ACTIVE", attempts=0, **fold.key_of(case)))
                await s.commit()
        assert _sqlstate(refused.value) == "23505"

    async with scratch.engine.begin() as conn:
        await conn.run_sync(_run, fold.migration.downgrade)
    assert set(await _unique_indexes(scratch.engine, scratch.name)) == BEFORE_2029
    async with scratch.engine.connect() as conn:
        assert await conn.run_sync(fold.read) == settled, "the downgrade keeps every row"

    async with scratch.engine.begin() as conn:
        await conn.run_sync(_run, fold.migration.upgrade)
    async with scratch.engine.connect() as conn:
        assert await conn.run_sync(fold.read) == settled
    assert set(await _unique_indexes(scratch.engine, scratch.name)) == set(INDEX_DEFS)
