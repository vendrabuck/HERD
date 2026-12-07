"""Postgres-live proof of the column bounds on a driver's name and file name (issue
#1803, INV-DRV-25).

A driver upload writes its `name` to `driver_packages.name` and its file name to
`filename` (both `varchar(255)`) and, as `<driver id>/<file name>`, to `storage_key`
(`varchar(512)`); a rename writes `name`. The unit suite runs on SQLite, which stores
a string of any length there, so it can only show the 422. Here the request session
is on PostgreSQL:

- an upload whose name or file name, and a rename whose name, is one character longer
  than its column answers 422 (the `string_too_long` item at `["body", "name"]`, or
  `Invalid file name: at most 255 characters`), no statement reaches the database,
  and nothing is written to the object store;
- the write the bound stands in front of, a package row holding such a name or file
  name, is refused by PostgreSQL with SQLSTATE 22001 at the flush, while a value of
  exactly the column's length (in characters of any width) is taken: before issue
  #1803 the upload stored the archive, met that refusal at the commit, and answered
  500 with the archive left in the store.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). The suite writes nothing: its inserts are rolled back.
"""

from __future__ import annotations

import io
import uuid

import pytest
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.driver_package import DriverPackage
from app.routers.drivers import FILENAME_TOO_LONG_DETAIL
from herd_common.column_text import column_length
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

# The unit-suite conftest sets DB_SCHEMA="", so the mapped tables carry no schema; the
# live database keeps them under "inventory".
INVENTORY_SCHEMA = "inventory"
ADMIN = {"sub": "00000000-0000-0000-0000-000000000001", "username": "admin", "role": "admin"}

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def live(monkeypatch):
    """The ASGI client with the request session on PostgreSQL, the statements the
    engine sent, and the calls made to the object store."""
    from app.services import driver_service

    stored: list[tuple] = []
    monkeypatch.setattr(driver_service, "upload_object", lambda *a: stored.append(("up", *a)))
    monkeypatch.setattr(driver_service, "delete_object", lambda *a: stored.append(("del", *a)))
    engine = create_async_engine(
        PG_DSN, connect_args={"server_settings": {"search_path": INVENTORY_SCHEMA}}
    )
    await assert_connected_schema(engine, INVENTORY_SCHEMA)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    async def _override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            c.factory = factory
            c.statements = statements
            c.stored = stored
            yield c
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


def _too_long_name(length: int) -> dict:
    return {
        "detail": [
            {
                "type": "string_too_long",
                "loc": ["body", "name"],
                "msg": f"String should have at most {length} characters",
            }
        ]
    }


def _zip_named(length: int) -> str:
    return "d" * (length - len(".zip")) + ".zip"


async def test_a_driver_name_or_file_name_one_past_its_column_is_a_422_with_no_statement(live):
    name_length = column_length(DriverPackage.name)
    file_length = column_length(DriverPackage.filename)
    form = {"name": "drv", "connection_type": "Hypervisor"}
    cases = [
        (
            "post",
            "/drivers",
            {
                "data": {**form, "name": "n" * (name_length + 1)},
                "files": {"file": ("d.zip", io.BytesIO(b"PK"), "application/zip")},
            },
            _too_long_name(name_length),
        ),
        (
            "post",
            "/drivers",
            {
                "data": form,
                "files": {"file": (_zip_named(file_length + 1), io.BytesIO(b"PK"), "x/zip")},
            },
            {"detail": FILENAME_TOO_LONG_DETAIL},
        ),
        (
            "put",
            f"/drivers/{uuid.uuid4()}/file",
            {"files": {"file": (_zip_named(file_length + 1), io.BytesIO(b"PK"), "x/zip")}},
            {"detail": FILENAME_TOO_LONG_DETAIL},
        ),
        (
            "put",
            f"/drivers/{uuid.uuid4()}",
            {"json": {"name": "n" * (name_length + 1)}},
            _too_long_name(name_length),
        ),
    ]
    for method, path, kwargs, answer in cases:
        live.statements.clear()
        resp = await live.request(method, path, **kwargs)
        assert (resp.status_code, resp.json()) == (422, answer), path
        assert live.statements == [], path
    assert live.stored == []


def _package(**values) -> DriverPackage:
    driver_id = uuid.uuid4()
    filename = values.get("filename", "d.zip")
    return DriverPackage(
        id=driver_id,
        name=values.get("name", f"drv-{driver_id}"),
        connection_type="Hypervisor",
        filename=filename,
        storage_key=f"{driver_id}/{filename}",
        size_bytes=2,
        sha256="0" * 64,
        uploaded_by="admin",
    )


@pytest.mark.parametrize("field", ["name", "filename"])
async def test_postgres_takes_a_package_at_the_column_length_and_refuses_one_more(live, field):
    length = column_length(getattr(DriverPackage, field))
    at_length = "\U0001d11e" * length if field == "name" else _zip_named(length)
    async with live.factory() as session:
        session.add(_package(**{field: at_length}))
        await session.flush()
        await session.rollback()
        session.add(_package(**{field: "x" * (length + 1)}))
        with pytest.raises(DBAPIError) as exc:
            await session.flush()
        await session.rollback()
    assert exc.value.orig.sqlstate == "22001"
