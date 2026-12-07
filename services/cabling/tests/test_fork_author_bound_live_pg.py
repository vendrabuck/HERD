"""Postgres-live proof of the bound on a fork's author (issue #1803, TOPO-SHAPE-11).

A fork create and a fork save write their request's `created_by` to
`fork_connections.created_by` and `fork_l3_routes.created_by`, both `varchar(150)`.
The unit suite (`tests/test_request_text_nul.py`) runs on SQLite, which stores a
string of any length there, so it can only show the schema's 422. Here the request
session is on PostgreSQL:

- a create or a save whose `created_by` is one character longer than its columns
  answers the 422 `string_too_long` at `["body", "created_by"]`, and no statement
  reaches the database;
- the write the bound stands in front of, a wiring row and a route row holding such
  an author, is refused by PostgreSQL with SQLSTATE 22001 at the flush, while an
  author of exactly the columns' length (in characters of any width) is taken.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). The suite writes nothing: its inserts are rolled back.
"""

from __future__ import annotations

import uuid

import pytest
from app.config import settings
from app.database import get_db
from app.main import app
from app.models.fork import ForkConnection, ForkL3Route, ForkStatus_ACTIVE, ReservationFork
from herd_common.column_text import column_length
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

# The unit-suite conftest sets DB_SCHEMA="", so the mapped tables carry no schema; the
# live database keeps them under "cabling".
CABLING_SCHEMA = "cabling"
INTERNAL_TOKEN = "fork-author-bound-token"

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def live(monkeypatch):
    """The ASGI client with the request session on PostgreSQL, and the list of
    statements the engine sent."""
    monkeypatch.setattr(settings, "internal_api_token", INTERNAL_TOKEN)
    engine = create_async_engine(
        PG_DSN, connect_args={"server_settings": {"search_path": CABLING_SCHEMA}}
    )
    await assert_connected_schema(engine, CABLING_SCHEMA)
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


async def test_a_fork_author_one_past_its_columns_is_a_422_with_no_statement(live):
    length = column_length(ForkConnection.created_by)
    reservation_id = str(uuid.uuid4())
    author = "a" * (length + 1)
    requests = [
        (
            "/internal/forks",
            {"reservation_id": reservation_id, "created_by": author, "member_device_ids": []},
        ),
        (
            f"/internal/forks/{reservation_id}/save",
            {
                "canvas_data": {"nodes": [], "edges": []},
                "created_by": author,
                "member_device_ids": [],
            },
        ),
    ]
    for path, body in requests:
        live.statements.clear()
        resp = await live.post(path, json=body, headers={"X-Internal-Token": INTERNAL_TOKEN})
        assert (resp.status_code, resp.json()) == (
            422,
            {
                "detail": [
                    {
                        "type": "string_too_long",
                        "loc": ["body", "created_by"],
                        "msg": f"String should have at most {length} characters",
                    }
                ]
            },
        ), path
        assert live.statements == [], path


def _rows(fork_id: uuid.UUID, author: str) -> list:
    return [
        ForkConnection(
            fork_id=fork_id,
            device_a_id=uuid.uuid4(),
            port_a="ge-0/0/1",
            device_b_id=uuid.uuid4(),
            port_b="ge-0/0/2",
            layer="L1",
            created_by=author,
        ),
        ForkL3Route(
            fork_id=fork_id,
            device_id=uuid.uuid4(),
            destination="192.0.2.0/24",
            interface="ge-0/0/1",
            route_key=f"key-{uuid.uuid4()}",
            created_by=author,
        ),
    ]


@pytest.mark.parametrize("row", [0, 1], ids=["fork_connections", "fork_l3_routes"])
async def test_postgres_takes_an_author_at_the_column_length_and_refuses_one_more(live, row):
    length = column_length(ForkConnection.created_by)
    assert column_length(ForkL3Route.created_by) == length
    async with live.factory() as session:
        fork = ReservationFork(reservation_id=uuid.uuid4(), status=ForkStatus_ACTIVE)
        session.add(fork)
        await session.flush()
        session.add(_rows(fork.id, "\U0001d11e" * length)[row])
        await session.flush()
        session.add(_rows(fork.id, "a" * (length + 1))[row])
        with pytest.raises(DBAPIError) as exc:
            await session.flush()
        await session.rollback()
    assert exc.value.orig.sqlstate == "22001"
