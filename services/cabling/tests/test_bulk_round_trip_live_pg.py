"""Postgres-live proof that HERD's own topology export, imported back unchanged, changes
no stored value of any topology or version, whatever names the topologies have (issue
#2382, TOPO-BULK-14, TOPO-BULK-16, TOPO-BULK-25).

The export lists its rows by name in the database's own collation, and of two topologies
of one name the row that came second used to be written over the first, so which one lost
its canvas was PostgreSQL's order to decide; and PostgreSQL, not SQLite, compares the
names and ids of the import's lookups. Through the real routes, with the request session
on Postgres: every name of `_topology_round_trip.NAMES` is stored three times, for one
owner twice and for another once, each with a canvas of its own, beside one topology of
each kind of canvas in `CANVASES`; the file, CSV and JSON, is imported back by each owner
and by an admin, a dry run and then a commit; and every stored column of every topology
and version is what it was.

Each test commits in a scratch schema of its own, dropped after, also when it fails
(`herd_common.pg_live_suite.scratch_schema`), so it needs no migrated schema and touches
no row of the database it is given. Env contract identical to the other live suites
(HERD_TEST_PG_DSN, HERD_TEST_PG_REQUIRED).
"""

from __future__ import annotations

import itertools

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies import get_current_user_payload
from app.main import app
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests import _topology_round_trip as lab

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def session_factory():
    async with scratch_schema(PG_DSN, Base.metadata, "topology_round_trip") as schema:
        engine = create_async_engine(
            PG_DSN, connect_args={"server_settings": {"search_path": schema}}
        )
        try:
            await assert_connected_schema(engine, schema)
            yield async_sessionmaker(engine, expire_on_commit=False)
        finally:
            await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_an_export_imported_back_by_anyone_changes_nothing_stored(session_factory, fmt):
    async def pg_db():
        async with session_factory() as session:
            yield session

    await lab.cable_every_pair(session_factory)
    pairs = list(itertools.permutations(lab.DEVICES, 2))
    owned = {"one": 0, "two": 0}
    for n, (name, owner) in enumerate(itertools.product(lab.NAMES, ("one", "one", "two"))):
        canvas = lab.pair_canvas(*pairs[n % len(pairs)], x=n)
        await lab.store(session_factory, name, lab.CALLERS[owner], canvas)
        owned[owner] += 1
    in_file = 0
    for canvas in lab.CANVASES.values():
        await lab.store(session_factory, "Kinds", lab.ONE, canvas)
        in_file += fmt == "json" or bool((canvas or {}).get("edges"))
    owned["one"] += in_file
    owned["admin"] = owned["one"] + owned["two"]

    app.dependency_overrides[get_db] = pg_db
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for caller, mine in owned.items():
                payload = lab.CALLERS[caller]
                app.dependency_overrides[get_current_user_payload] = lambda who=payload: who
                with lab.lab_services():
                    rows = await lab.assert_round_trip_changes_nothing(client, session_factory, fmt)
                assert len(rows) == owned["admin"]
                assert [r["reason"] for r in rows if r["action"] == "update"] == [None] * mine
                others = [r["reason"] for r in rows if r["action"] == "reject"]
                assert len(others) == owned["admin"] - mine
                assert all(reason.startswith("not_authorized: ") for reason in others)
    finally:
        app.dependency_overrides.clear()
