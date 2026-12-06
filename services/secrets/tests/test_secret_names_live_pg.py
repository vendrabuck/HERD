"""Postgres-live proof of the internal read by name for a name no create could have
stored (issue #1703, OPS-SECRET-9).

The unit suites run on SQLite, which stores a NUL character and compares it like any
other, so there a NUL in the by-name read is an ordinary miss. PostgreSQL refuses a
NUL in a bound text value. Measured on PostgreSQL 16 with asyncpg before issue #1703:
`GET /internal/secrets/by-name/%00/value` with the internal token answered 500, the
select raising `sqlalchemy.exc.DBAPIError` from asyncpg's
`CharacterNotInRepertoireError`, SQLSTATE 22021. Through the real route, with the
request session on PostgreSQL:

- a name holding each refused character (the edges of each Cc run and the two
  separators), first, in the middle, or last, percent-encoded as a caller sends it,
  and a name past 255 characters, answer 404 `Secret not found`, and no statement
  reaches the database;
- a name a create could store but the table does not hold (the characters just
  outside the refused runs, two format characters, a character outside the BMP, and
  255 characters) answers the same 404 from a query PostgreSQL runs;
- the route's own select, run with a NUL in the bound name, is refused by PostgreSQL
  with SQLSTATE 22021: the reason the route checks the name first.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). The suite writes nothing: it needs only the migrated secrets
schema (the gate's, or a database with `infra/postgres/init.sql` and the secrets
migrations applied), and every name it looks up carries a random tag, so no foreign
row can match one.
"""

from __future__ import annotations

import uuid
from urllib.parse import quote

import pytest
from app.database import get_db
from app.main import app
from app.models import Secret
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

# The unit-suite conftest sets DB_SCHEMA="", so the mapped tables carry no schema;
# the live database keeps them under "secrets".
_CONNECT_ARGS = {"server_settings": {"search_path": "secrets"}}
TOKEN = {"X-Internal-Token": "test-token"}
NOT_FOUND = {"detail": "Secret not found"}

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

REFUSED = ["\x00", "\x01", "\t", "\n", "\x1f", "\x7f", "\x80", "\x9f", "\u2028", "\u2029"]
ALLOWED = [" ", "~", "\xa0", "\u2027", "\u202a", "\u200b", "\ufeff", "\U0001d11e"]


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def live():
    """The ASGI client with the request session on PostgreSQL, and the list of
    statements the engine sent (cleared by `_get`)."""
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


async def _get(live, name: str):
    live.statements.clear()
    resp = await live.get(f"/internal/secrets/by-name/{quote(name, safe='')}/value", headers=TOKEN)
    return resp, len(live.statements)


@pytest.mark.parametrize("position", ["first", "middle", "last"])
@pytest.mark.parametrize("character", REFUSED, ids=[f"U+{ord(c):04X}" for c in REFUSED])
async def test_a_refused_character_is_the_ordinary_404_with_no_query(live, character, position):
    tag = uuid.uuid4().hex[:10]
    name = {
        "first": f"{character}pg-live-{tag}",
        "middle": f"pg-live{character}{tag}",
        "last": f"pg-live-{tag}{character}",
    }[position]
    resp, statements = await _get(live, name)
    assert resp.status_code == 404, resp.text
    assert resp.json() == NOT_FOUND
    assert statements == 0


@pytest.mark.parametrize("length", [256, 300])
async def test_a_name_past_the_column_is_the_ordinary_404_with_no_query(live, length):
    tag = uuid.uuid4().hex[:10]
    resp, statements = await _get(live, tag + "n" * (length - len(tag)))
    assert resp.status_code == 404, resp.text
    assert resp.json() == NOT_FOUND
    assert statements == 0


@pytest.mark.parametrize(
    "name",
    [*(f"pg-live{c}{{tag}}" for c in ALLOWED), "{tag}" + "n" * 245],
    ids=[*(f"U+{ord(c):04X}" for c in ALLOWED), "255-characters"],
)
async def test_a_storable_unknown_name_is_the_ordinary_404_from_a_query(live, name):
    name = name.format(tag=uuid.uuid4().hex[:10])
    resp, statements = await _get(live, name)
    assert resp.status_code == 404, resp.text
    assert resp.json() == NOT_FOUND
    assert statements == 1


async def test_postgres_refuses_a_nul_in_the_routes_select(live):
    async with live.factory() as session:
        with pytest.raises(DBAPIError) as exc:
            await session.execute(select(Secret).where(Secret.name == "pg-live\x00nul"))
    assert exc.value.orig.sqlstate == "22021"
    assert type(exc.value.orig.__cause__).__name__ == "CharacterNotInRepertoireError"
