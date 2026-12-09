"""Postgres-live proof of the column bounds on a manual execute's request (issue #1803,
CFG-EXEC-16).

The unit suite (`tests/test_request_text_nul.py`) runs on SQLite, which stores a
string of any length in a `varchar(n)` column, so there it can only show the schema's
422. Here the request session is on PostgreSQL:

- `POST /execute` whose `action`, `port_a`, or `port_b` is one character longer than
  its column answers the 422 `string_too_long` at that field, and no statement
  reaches the database, so no run row is written;
- the write the bound stands in front of, a run row holding such a value, is refused
  by PostgreSQL with SQLSTATE 22001 at the flush, while a value of exactly the
  column's length (in characters of any width) is taken: before issue #1803 the route
  met that refusal when `run_driver_action` wrote the run, and answered 500;
- the run list's `status` filter, compared with `execution_runs.status` and never
  written, needs no bound: an over-long value matches no row and answers 200 with an
  empty page, as it does on SQLite.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). The suite writes nothing: its inserts are rolled back.
"""

from __future__ import annotations

import uuid

import jwt
import pytest
from app.database import get_db
from app.main import app
from app.models.execution_run import ExecutionRun
from app.routers import executions as ex_router
from herd_common.column_text import column_length
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

# The unit-suite conftest sets DB_SCHEMA="", so the mapped tables carry no schema; the
# live database keeps them under "execution".
EXECUTION_SCHEMA = "execution"
SECRET_KEY = "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"
_BOUNDED = {
    "action": ExecutionRun.action,
    "port_a": ExecutionRun.port_a,
    "port_b": ExecutionRun.port_b,
}

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


def _admin() -> dict:
    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "role": "admin", "username": "probe"},
        SECRET_KEY,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def live():
    """The ASGI client with the request session on PostgreSQL, and the list of
    statements the engine sent."""
    engine = create_async_engine(
        PG_DSN, connect_args={"server_settings": {"search_path": EXECUTION_SCHEMA}}
    )
    await assert_connected_schema(engine, EXECUTION_SCHEMA)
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


@pytest.mark.parametrize("field", sorted(_BOUNDED))
async def test_an_execute_one_past_a_column_is_a_422_with_no_statement(live, monkeypatch, field):
    async def _no_device(*args, **kwargs):
        raise AssertionError("a refused execute reads no device")

    monkeypatch.setattr(ex_router, "fetch_device", _no_device)
    length = column_length(_BOUNDED[field])
    body = {
        "device_id": str(uuid.uuid4()),
        "user_id": str(uuid.uuid4()),
        "action": "configure",
        field: "x" * (length + 1),
    }
    live.statements.clear()
    resp = await live.post("/execute", json=body, headers=_admin())
    assert (resp.status_code, resp.json()) == (
        422,
        {
            "detail": [
                {
                    "type": "string_too_long",
                    "loc": ["body", field],
                    "msg": f"String should have at most {length} characters",
                }
            ]
        },
    )
    assert live.statements == []


def _run(**values) -> ExecutionRun:
    return ExecutionRun(
        device_id=uuid.uuid4(),
        driver_id=uuid.uuid4(),
        driver_sha256="sha",
        status="PENDING",
        user_id=uuid.uuid4(),
        input_params={},
        **{"action": "configure", "initiator": "user", **values},
    )


@pytest.mark.parametrize("field", sorted(_BOUNDED))
async def test_postgres_takes_a_run_at_the_column_length_and_refuses_one_more(live, field):
    length = column_length(_BOUNDED[field])
    async with live.factory() as session:
        session.add(_run(**{field: "\U0001d11e" * length}))
        await session.flush()
        await session.rollback()
        session.add(_run(**{field: "x" * (length + 1)}))
        with pytest.raises(DBAPIError) as exc:
            await session.flush()
        await session.rollback()
    assert exc.value.orig.sqlstate == "22001"


async def test_an_over_long_status_filter_matches_no_run(live):
    resp = await live.get(
        "/runs",
        params={"status": "S" * (column_length(ExecutionRun.status) + 100)},
        headers=_admin(),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"] == []
