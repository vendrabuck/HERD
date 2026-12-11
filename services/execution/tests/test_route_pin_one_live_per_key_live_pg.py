"""Postgres-live proof that one (reservation, switch) key holds at most one live route pin
(issue #2007, WIRE-LEDGER-3, WIRE-LEDGER-19).

Invariant: a route pin that is not RELEASED is the only such pin of its key, and
PostgreSQL is the arbiter of it (`uq_route_live_per_res_device`). Here:

  - the execution schema the gate migrated holds the index with its exact definition,
    and not the ACTIVE-only index it replaced;
  - the index refuses a second live pin of a key, in every pair of live statuses, with
    SQLSTATE 23505, and takes a RELEASED pin beside a live one;
  - each insert branch losing its insert to another writer's pin of the key, in both
    orders of every pair (tests/_route_pin_races.py), on two sessions: PostgreSQL
    refuses the loser's insert, the loser rolls back and goes through its update branch,
    and the key ends with one live pin holding what the serial order leaves;
  - the READ COMMITTED double insert WIRE-LEDGER-19 states: two failure writes by key
    wait in their FOR UPDATE reads on a pin that another connection then releases, both
    read no pin, and both insert; the second insert is refused, retried, and written on
    the first's pin, so the key ends with one live pin holding both failures' attempts;
  - migration 0028 on a schema seeded with every layout of
    tests/_route_pin_fold_cases.py (an ACTIVE and a FAILED pin, two FAILED pins, three
    pins, frozen keys, a key with only RELEASED pins, and keys left as they are): the
    upgrade settles each key, run twice; the keys it must leave are byte-identical in
    their row text; the index is built and refuses a second live pin; the downgrade
    restores the ACTIVE-only index and undoes no settlement; a second upgrade changes
    nothing.

Used ledger (issue #819 and docs/specs/TESTING.md): every test but the first runs in a
scratch schema of its own, created and committed for the test and dropped after, whose
`route_assignments` and `reservation_wiring_state` are built from the models (the
migration test then swaps in the index as it stood before #2007). In the gate's
`_gate-pg-live-tests` phase the suite writes nothing to the gate's execution schema: its
only statements there are the catalog read of the first test, the scratch schemas'
CREATE and DROP, and the schema check. Each scratch schema holds, beside the key a test
writes, pins of other keys, which are asserted unchanged.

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
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.route_assignment import RouteAssignment
from app.services import route_service
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests import _route_pin_fold_cases as fold
from tests import _route_pin_races as races
from tests._route_pin_index import restore_pre_2007_index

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
LIVE_INDEX_DEF = (
    "CREATE UNIQUE INDEX uq_route_live_per_res_device ON {schema}.route_assignments "
    "USING btree (reservation_id, device_id) WHERE ((status)::text <> 'RELEASED'::text)"
)


def _engine(schema: str, application_name: str | None = None):
    settings = {"search_path": schema, "lock_timeout": LOCK_TIMEOUT}
    if application_name is not None:
        settings["application_name"] = application_name
    return create_async_engine(PG_DSN, connect_args={"server_settings": settings})


class _Scratch:
    """A scratch schema, its engines, and the key a test writes."""

    def __init__(self, name: str, engine):
        self.name = name
        self.engine = engine
        self.sf = async_sessionmaker(engine, expire_on_commit=False)
        self.res, self.sw = uuid.uuid4(), uuid.uuid4()
        self._engines: list = []

    def tagged(self):
        """A session factory whose backend carries its own application_name."""
        app = f"herd-test-2007-{uuid.uuid4().hex[:10]}"
        engine = _engine(self.name, app)
        self._engines.append(engine)
        return async_sessionmaker(engine, expire_on_commit=False), app

    async def insert(self, res, sw, status, intended=None):
        async with self.sf() as s:
            row = RouteAssignment(
                reservation_id=res,
                device_id=sw,
                routes=races.WIN_ROUTES,
                status=status,
                intended=intended or ("RELEASED" if status == "RELEASED" else "ACTIVE"),
                attempts=1 if status == "FAILED" else 0,
            )
            s.add(row)
            await s.commit()
            return row.id

    async def pins(self, res=None, sw=None) -> list[tuple]:
        async with self.sf() as s:
            rows = (
                await s.execute(
                    select(RouteAssignment)
                    .where(
                        RouteAssignment.reservation_id == (res or self.res),
                        RouteAssignment.device_id == (sw or self.sw),
                    )
                    .order_by(RouteAssignment.id)
                )
            ).scalars()
            return [(r.id, r.status, r.intended, r.attempts, r.last_error, r.routes) for r in rows]

    async def live(self) -> list[tuple]:
        return [p for p in await self.pins() if p[1] != "RELEASED"]

    async def seed_foreign(self) -> dict:
        """A FAILED pin of another reservation on the switch, an ACTIVE pin of the
        reservation on another switch; answer their keys' pins."""
        keys = [(uuid.uuid4(), self.sw, "FAILED"), (self.res, uuid.uuid4(), "ACTIVE")]
        for res, sw, status in keys:
            await self.insert(res, sw, status)
        return {(res, sw): await self.pins(res, sw) for res, sw, _status in keys}

    async def foreign_unchanged(self, before: dict) -> bool:
        return {key: await self.pins(*key) for key in before} == before

    async def dispose(self):
        for engine in self._engines:
            await engine.dispose()
        await self.engine.dispose()


@pytest.fixture
async def scratch():
    """A scratch schema with the ledger the models build, one-live-pin index included."""
    execution = _engine(EXECUTION_SCHEMA)
    await assert_connected_schema(execution, EXECUTION_SCHEMA)
    name = f"route_pin_2007_{uuid.uuid4().hex[:12]}"
    async with execution.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{name}"'))
    led = _Scratch(name, _engine(name))
    try:
        await assert_connected_schema(led.engine, name)
        async with led.engine.begin() as conn:
            await conn.run_sync(
                lambda c: Base.metadata.create_all(
                    c, tables=[RouteAssignment.__table__, ReservationWiringState.__table__]
                )
            )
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
                "AND tablename = 'route_assignments' AND indexname LIKE 'uq%'"
            ),
            {"s": schema},
        )
        return {r[0]: r[1] for r in rows.all()}


def _sqlstate(exc: IntegrityError) -> str | None:
    cause = exc.orig.__cause__ if exc.orig is not None else None
    return getattr(cause, "sqlstate", None) if isinstance(cause, asyncpg.PostgresError) else None


# --- the index ------------------------------------------------------------------------


async def test_the_execution_schema_holds_one_live_pin_per_key():
    """The gate's execution schema, migrated to head (or built by create_all): the index
    with its exact definition, and not the ACTIVE-only index it replaced."""
    engine = _engine(EXECUTION_SCHEMA)
    try:
        await assert_connected_schema(engine, EXECUTION_SCHEMA)
        indexes = await _unique_indexes(engine, EXECUTION_SCHEMA)
    finally:
        await engine.dispose()
    assert indexes == {
        "uq_route_live_per_res_device": LIVE_INDEX_DEF.format(schema=EXECUTION_SCHEMA)
    }


LIVE = [("ACTIVE", "ACTIVE"), ("FAILED", "ACTIVE"), ("FAILED", "RELEASED")]


@pytest.mark.parametrize("first", LIVE, ids=lambda p: "-".join(p))
@pytest.mark.parametrize("second", LIVE, ids=lambda p: "-".join(p))
async def test_the_index_refuses_a_second_live_pin_with_sqlstate_23505(scratch, first, second):
    foreign = await scratch.seed_foreign()
    await scratch.insert(scratch.res, scratch.sw, *first)
    with pytest.raises(IntegrityError) as refused:
        await scratch.insert(scratch.res, scratch.sw, *second)
    assert _sqlstate(refused.value) == "23505"
    assert len(await scratch.live()) == 1
    assert await scratch.foreign_unchanged(foreign)


@pytest.mark.parametrize("live", LIVE, ids=lambda p: "-".join(p))
async def test_the_index_takes_a_released_pin_beside_a_live_one(scratch, live):
    await scratch.insert(scratch.res, scratch.sw, "RELEASED")
    await scratch.insert(scratch.res, scratch.sw, *live)
    await scratch.insert(scratch.res, scratch.sw, "RELEASED")
    assert len(await scratch.pins()) == 3 and len(await scratch.live()) == 1


# --- each insert branch losing to another writer, both orders ---------------------------


@pytest.mark.parametrize(
    ("loser", "winner"), list(races.RACES), ids=["-loses-to-".join(k) for k in races.RACES]
)
async def test_an_insert_that_loses_to_another_writers_pin_writes_through_its_update_branch(
    scratch, loser, winner
):
    foreign = await scratch.seed_foreign()
    row, inserts = await races.race(scratch.sf, loser, winner, scratch.res, scratch.sw)
    live = await scratch.live()
    assert len(live) == 1, live
    assert len(await scratch.pins()) == 1, "nothing was inserted beside the winner"
    assert live[0][1:] == races.RACES[(loser, winner)]
    assert row is not None and row.id == live[0][0]
    assert inserts == [False], "the loser's one insert was refused by PostgreSQL"
    assert await scratch.foreign_unchanged(foreign)


# --- WIRE-LEDGER-19: two failure writes that waited on one released pin -----------------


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


@pytest.mark.parametrize("intended", ["RELEASED", "ACTIVE"])
async def test_two_failure_writes_that_waited_on_a_released_pin_end_with_one_live_pin(
    scratch, intended
):
    """Both failure writes read the key FOR UPDATE while another connection holds its one
    pin; the holder releases the pin and commits; READ COMMITTED re-checks the released
    pin, so both reads find no live pin and both insert. Before #2007 the key was left
    with two live pins (WIRE-LEDGER-19); now PostgreSQL refuses the second insert and its
    writer writes its failure on the first's pin."""
    foreign = await scratch.seed_foreign()
    pin = await scratch.insert(scratch.res, scratch.sw, "ACTIVE")
    writers = [scratch.tagged(), scratch.tagged()]
    inserts: dict[str, list[bool]] = {app: [] for _sf, app in writers}
    sessions: dict = {}
    real_insert = route_service._insert_live_pin

    async def recorded_insert(db, row):
        committed = await real_insert(db, row)
        inserts[sessions[id(db)]].append(committed)
        return committed

    async def write(sf, app, attempts):
        async with sf() as s:
            sessions[id(s)] = app
            return await route_service.record_route_failed(
                s, scratch.res, scratch.sw, races.LOSE_ROUTES, attempts, app, intended=intended
            )

    holder = await scratch.engine.connect()
    try:
        await holder.begin()
        await holder.execute(
            text(
                "UPDATE route_assignments SET status = 'RELEASED', intended = 'RELEASED', "
                "released_at = now() WHERE id = :id"
            ),
            {"id": pin},
        )
        with patch.object(route_service, "_insert_live_pin", new=recorded_insert):
            tasks = [
                asyncio.ensure_future(write(sf, app, attempts))
                for (sf, app), attempts in zip(writers, (3, 4), strict=True)
            ]
            waited = [await _seen_waiting(scratch.engine, app) for _sf, app in writers]
            await holder.commit()
            rows = await asyncio.wait_for(asyncio.gather(*tasks), COORDINATION_TIMEOUT * 2)
    finally:
        await holder.close()
    assert waited == [True, True], "both failure writes waited on the held pin"
    live = await scratch.live()
    assert len(live) == 1, live
    assert {r.id for r in rows} == {live[0][0]}
    status, got_intended, attempts, last_error, routes = live[0][1:]
    assert (status, got_intended, attempts, routes) == ("FAILED", intended, 7, races.LOSE_ROUTES)
    assert last_error in {app for _sf, app in writers}
    # One writer inserted; the other's insert was refused and it wrote on that pin.
    assert sorted(map(tuple, inserts.values())) == [(False,), (True,)]
    assert await scratch.foreign_unchanged(foreign)


# --- migration 0028 -------------------------------------------------------------------


def _run(sync_conn, step) -> None:
    with Operations.context(MigrationContext.configure(sync_conn)):
        step()


async def _row_text(engine, ids) -> dict:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT id, t::text FROM route_assignments t WHERE id = ANY(:ids)"),
            {"ids": list(ids)},
        )
        return {r[0]: r[1] for r in rows.all()}


async def test_migration_0028_settles_every_layout_twice_and_round_trips(scratch):
    assert fold.migration._schema is None
    await restore_pre_2007_index(scratch.engine)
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
            "uq_route_live_per_res_device": LIVE_INDEX_DEF.format(schema=scratch.name)
        }

    res, sw = fold.key_of("three-pins")
    with pytest.raises(IntegrityError) as refused:
        await scratch.insert(res, sw, "FAILED")
    assert _sqlstate(refused.value) == "23505"

    async with scratch.engine.begin() as conn:
        await conn.run_sync(_run, fold.migration.downgrade)
    indexes = await _unique_indexes(scratch.engine, scratch.name)
    assert set(indexes) == {"uq_route_active_per_res_device"}
    assert "WHERE ((status)::text = 'ACTIVE'::text)" in indexes["uq_route_active_per_res_device"]
    async with scratch.engine.connect() as conn:
        assert await conn.run_sync(fold.read) == settled, "the downgrade undoes no settlement"

    async with scratch.engine.begin() as conn:
        await conn.run_sync(_run, fold.migration.upgrade)
    async with scratch.engine.connect() as conn:
        assert await conn.run_sync(fold.read) == settled
    assert set(await _unique_indexes(scratch.engine, scratch.name)) == {
        "uq_route_live_per_res_device"
    }
