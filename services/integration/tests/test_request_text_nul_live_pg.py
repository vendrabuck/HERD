"""Postgres-live proof of the NUL refusal on a webhook's target URL and description
(issue #1764, INTEG-HOOK-29).

The unit suites run on SQLite, which stores a NUL character like any other, so there
`tests/test_request_text_nul.py` can only show the schema's 422. Here the request
session is on PostgreSQL:

- a registration whose target URL or description holds a NUL answers the 422
  `text_holds_nul` at that field, no statement reaches the database, and no signing
  key is stored in the secrets service (the conftest's fake);
- the write the refusal stands in front of, a target URL or a description holding a
  NUL bound into `webhook_subscriptions`, is refused by PostgreSQL with SQLSTATE
  22021: before issue #1764 the route stored the signing key, met this refusal at
  the commit, removed the key again, and answered 500.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). The suite writes nothing: it needs only the migrated
integration schema, and its statements update rows by a random id no row holds.
"""

from __future__ import annotations

import uuid

import jwt
import pytest
from app.database import get_db
from app.main import app
from app.models.webhook import WebhookSubscription
from herd_common.column_text import NUL_TEXT_MESSAGE, NUL_TEXT_TYPE
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

# The unit-suite conftest sets DB_SCHEMA="", so the mapped tables carry no schema;
# the live database keeps them under "integration".
_CONNECT_ARGS = {"server_settings": {"search_path": "integration"}}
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
    await assert_connected_schema(engine, "integration")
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


@pytest.mark.parametrize(
    ("field", "body"),
    [
        ("target_url", {"target_url": "https://example.com/\x00hook"}),
        ("description", {"target_url": "https://example.com/hook", "description": "a\x00"}),
    ],
    ids=["target_url", "description"],
)
async def test_a_registration_with_a_nul_is_a_422_with_no_query_and_no_key(
    live, fake_secrets, field, body
):
    live.statements.clear()
    resp = await live.post(
        "/webhooks", json={"event_types": ["reservation.created"], **body}, headers=_admin()
    )
    assert resp.status_code == 422, resp.text
    assert [(e["type"], e["loc"], e["msg"]) for e in resp.json()["detail"]] == [
        (NUL_TEXT_TYPE, ["body", field], NUL_TEXT_MESSAGE)
    ]
    assert live.statements == []
    assert fake_secrets.calls == []


@pytest.mark.parametrize(
    "values",
    [{"target_url": "https://example.com/\x00hook"}, {"description": "a\x00"}],
    ids=["target_url", "description"],
)
async def test_postgres_refuses_a_nul_in_a_subscription(live, values):
    async with live.factory() as session:
        with pytest.raises(DBAPIError) as exc:
            await session.execute(
                update(WebhookSubscription)
                .where(WebhookSubscription.id == uuid.uuid4())
                .values(**values)
            )
        await session.rollback()
    assert exc.value.orig.sqlstate == "22021"
