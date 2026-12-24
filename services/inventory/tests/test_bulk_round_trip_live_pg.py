"""Postgres-live proof that HERD's own export, imported back unchanged, changes no stored
value of any device or template, whatever characters the names hold (issue #2377,
INV-BULK-8, INV-BULK-12, INV-BULK-14).

The export lists its rows by name in the database's own collation, and the row that came
second used to be written over the first, so which device or template lost its values was
PostgreSQL's order to decide; and PostgreSQL, not SQLite, compares the names of the
import's lookups. Through the real routes, with the request session on Postgres: every
name of `_names_apart.NAMES` is stored at once as a device, a template, a template's
driver, and a dynamic template's hypervisor; the device file and the template file, CSV
and JSON, are imported back by a dry run and by a commit; every row is an `update` of its
own row, and every stored column is what it was (after a commit, but for the update's own
stamps).

Each test commits in a scratch schema of its own, dropped after
(`herd_common.pg_live_suite.scratch_schema`), so it needs no migrated schema and touches
no row of the database it is given. Env contract identical to the other live suites
(HERD_TEST_PG_DSN, HERD_TEST_PG_REQUIRED).
"""

from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device
from app.models.template import DeviceTemplate
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._names_apart import NAMES, assert_round_trip_changes_nothing, seed_every_name

_PG = pg_live_target()
PG_DSN = _PG.dsn

ADMIN = {"sub": "00000000-0000-0000-0000-00000000a005", "role": "admin", "username": "pg"}

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def session_factory():
    async with scratch_schema(PG_DSN, Base.metadata, "bulk_round_trip") as schema:
        engine = create_async_engine(
            PG_DSN, connect_args={"server_settings": {"search_path": schema}}
        )
        await assert_connected_schema(engine, schema)
        yield async_sessionmaker(engine, expire_on_commit=False)
        await engine.dispose()


@pytest.fixture
async def client(session_factory):
    async def pg_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = pg_db
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    transport = httpx.ASGITransport(app=app)
    with patch("app.services.driver_service.upload_object"):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    app.dependency_overrides.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize(
    "kind, model, count",
    [("devices", Device, len(NAMES)), ("templates", DeviceTemplate, 2 * len(NAMES))],
)
async def test_an_export_of_names_an_import_could_confuse_changes_nothing_stored(
    client, session_factory, kind, model, count, fmt
):
    async def stored_rows() -> list[dict]:
        async with session_factory() as db:
            rows = await db.execute(select(model.__table__).order_by(model.__table__.c.id))
            return [dict(row) for row in rows.mappings()]

    await seed_every_name(client, session_factory)
    assert len(await stored_rows()) == count
    for dry_run in (True, False):
        await assert_round_trip_changes_nothing(client, stored_rows, kind, fmt, dry_run)
