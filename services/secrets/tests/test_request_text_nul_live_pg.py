"""Postgres-live proof of the NUL refusal on a secret's description (issue #1764,
OPS-SECRET-30).

The unit suites run on SQLite, which stores a NUL character like any other, so there
`tests/test_request_text_nul.py` can only show the schema's 422. Here the request
session is on PostgreSQL:

- a create and an update whose description holds a NUL answer the 422
  `text_holds_nul` at `["body", "description"]`, and no statement reaches the
  database;
- the write the refusal stands in front of, a description holding a NUL bound into
  `secrets.description`, is refused by PostgreSQL with SQLSTATE 22021, the 500 the
  routes answered before issue #1764.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). The suite writes nothing: it needs only the migrated secrets
schema, and its one statement updates rows by a random name no row holds.
"""

from __future__ import annotations

import uuid

import jwt
import pytest
from app.database import get_db
from app.main import app
from app.models import Secret
from herd_common.column_text import NUL_TEXT_MESSAGE, NUL_TEXT_TYPE
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

# The unit-suite conftest sets DB_SCHEMA="", so the mapped tables carry no schema;
# the live database keeps them under "secrets".
_CONNECT_ARGS = {"server_settings": {"search_path": "secrets"}}
SECRET_KEY = "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


def _admin() -> dict:
    token = jwt.encode({"sub": str(uuid.uuid4()), "role": "admin"}, SECRET_KEY, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def live():
    """The ASGI client with the request session on PostgreSQL, and the list of
    statements the engine sent."""
    engine = create_async_engine(PG_DSN, connect_args=_CONNECT_ARGS)
    await assert_connected_schema(engine, "secrets")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    async def _override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            c.factory = factory
            c.statements = statements
            yield c
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


async def test_a_create_and_an_update_with_a_nul_description_are_a_422_with_no_query(live):
    sends = [
        (
            live.post,
            "/secrets",
            {
                "name": f"pg-live-{uuid.uuid4().hex[:10]}",
                "data": {"p": "x"},
                "description": "a\x00",
            },
        ),
        (live.put, f"/secrets/{uuid.uuid4()}", {"description": "a\x00"}),
    ]
    for send, path, body in sends:
        live.statements.clear()
        resp = await send(path, json=body, headers=_admin())
        assert resp.status_code == 422, resp.text
        assert [(e["type"], e["loc"], e["msg"]) for e in resp.json()["detail"]] == [
            (NUL_TEXT_TYPE, ["body", "description"], NUL_TEXT_MESSAGE)
        ]
        assert live.statements == []


async def test_postgres_refuses_a_nul_in_a_description(live):
    async with live.factory() as session:
        with pytest.raises(DBAPIError) as exc:
            await session.execute(
                update(Secret)
                .where(Secret.name == f"pg-live-{uuid.uuid4().hex}")
                .values(description="a\x00")
            )
        await session.rollback()
    assert exc.value.orig.sqlstate == "22021"
