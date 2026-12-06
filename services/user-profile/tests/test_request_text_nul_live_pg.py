"""Postgres-live proof of the NUL refusal on a user's preferences (issue #1764,
OPS-PREF-8).

The unit suites run on SQLite, which stores a NUL character like any other, so there
`tests/test_request_text_nul.py` can only show the schema's 422. Here the request
session is on PostgreSQL:

- a PUT and a PATCH whose preferences hold a NUL, in a value or in a key, answer the
  422 `text_holds_nul` at that field, and no statement reaches the database;
- the write the refusal stands in front of, a preference object holding a NUL bound
  into a `jsonb` column of `user_preferences`, is refused by PostgreSQL with SQLSTATE
  22P05 (a jsonb value cannot hold the escape `\\u0000`), the 500 these routes
  answered before issue #1764.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). The suite writes nothing: it needs only the migrated
user-profile schema, and its statements update rows by a random user id no row holds.
"""

from __future__ import annotations

import uuid

import pytest
from app.database import get_db
from app.main import app
from app.models.preferences import UserPreferences
from app.routers.preferences import get_current_user_payload
from herd_common.column_text import NUL_TEXT_MESSAGE, NUL_TEXT_TYPE
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

# The unit-suite conftest sets DB_SCHEMA="", so the mapped tables carry no schema;
# the live database keeps them under "user_profile".
_CONNECT_ARGS = {"server_settings": {"search_path": "user_profile"}}

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def live():
    """The ASGI client with the request session on PostgreSQL, and the list of
    statements the engine sent."""
    engine = create_async_engine(PG_DSN, connect_args=_CONNECT_ARGS)
    await assert_connected_schema(engine, "user_profile")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    async def _override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(uuid.uuid4()),
        "role": "user",
    }
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            c.factory = factory
            c.statements = statements
            yield c
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.parametrize("method", ["put", "patch"])
@pytest.mark.parametrize("extras", [{"note": "a\x00"}, {"a\x00": "note"}], ids=["value", "key"])
async def test_preferences_holding_a_nul_are_a_422_with_no_query(live, method, extras):
    live.statements.clear()
    resp = await getattr(live, method)("/preferences", json={"extras": extras})
    assert resp.status_code == 422, resp.text
    assert [(e["type"], e["loc"], e["msg"]) for e in resp.json()["detail"]] == [
        (NUL_TEXT_TYPE, ["body", "extras"], NUL_TEXT_MESSAGE)
    ]
    assert live.statements == []


@pytest.mark.parametrize("extras", [{"note": "a\x00"}, {"a\x00": "note"}], ids=["value", "key"])
async def test_postgres_refuses_a_nul_in_a_jsonb_preference(live, extras):
    async with live.factory() as session:
        with pytest.raises(DBAPIError) as exc:
            await session.execute(
                update(UserPreferences)
                .where(UserPreferences.user_id == uuid.uuid4())
                .values(extras=extras)
            )
        await session.rollback()
    assert exc.value.orig.sqlstate == "22P05"
