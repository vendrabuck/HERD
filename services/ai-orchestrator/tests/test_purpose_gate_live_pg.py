"""Postgres-live proof of where the internal purpose route failed (issue #2662, AI-PURPOSE-14): a
database that is gone, locked, or out of pooled connections answers `failed_before_asking`, in
time and without a model request, and one that is lost while the model works takes no
classification away.

The route, the AIClient, and the OpenAI SDK are the real ones, and the model is an endpoint of
the test's own on a Unix socket, which counts its requests. SQLite has one connection and no
lock to wait for, so it can show none of it.

Env contract identical to the other live suites (HERD_TEST_PG_DSN, HERD_TEST_PG_REQUIRED).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import httpx
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.ai_usage import AIUsage
from app.routes import purpose_classification
from app.services import purpose_signals
from app.services.ai_client import AIClient, get_ai_client
from app.services.providers.openai_provider import OpenAICompatProvider
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from tests.test_structured_call_route import DISTRIBUTION, INTERNAL_BODY

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

POOL_SIZE = 2
# Longer than any test waits: an answer that comes at all came from the route's own bound.
POOL_TIMEOUT_S = 3600
PATIENCE_S = 60
REPLY = {
    "id": "x",
    "object": "chat.completion",
    "created": 1,
    "model": "m",
    "choices": [
        {
            "index": 0,
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c",
                        "type": "function",
                        "function": {
                            "name": "classify_purpose",
                            "arguments": json.dumps(DISTRIBUTION),
                        },
                    }
                ],
            },
        }
    ],
    "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
}


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


async def _nothing() -> None: ...


@dataclass
class World:
    engine: AsyncEngine
    # Connections of the test's own, outside the pool of the service.
    other: AsyncEngine
    asked: int = 0
    while_the_model_works: Callable[[], Awaitable[None]] = field(default=_nothing)

    async def classify(self) -> tuple[int, dict]:
        async with asyncio.timeout(PATIENCE_S):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test", timeout=None
            ) as client:
                resp = await client.post(
                    "/internal/classify-purpose",
                    json=INTERNAL_BODY,
                    headers={"X-Internal-Token": "internal-test-token"},
                )
        assert self.engine.sync_engine.pool.checkedout() == 0
        return resp.status_code, resp.json()

    async def run(self, statement: str) -> None:
        async with self.other.begin() as conn:
            await conn.execute(text(statement))

    async def booked(self) -> list[int]:
        async with self.other.connect() as conn:
            return list((await conn.execute(select(AIUsage.input_tokens))).scalars())


@pytest.fixture
async def world(monkeypatch, tmp_path) -> AsyncIterator[World]:
    async def no_fork(client, reservation_id):
        return None

    monkeypatch.setattr(settings, "ai_api_key", "sk-test")
    monkeypatch.setattr(settings, "ai_daily_token_quota", 10**9)
    monkeypatch.setattr(settings, "ai_purpose_classification_enabled", True)
    monkeypatch.setattr(settings, "internal_api_token", "internal-test-token")
    monkeypatch.setattr(purpose_signals, "_fetch_fork_internal", no_fork)
    monkeypatch.setattr(purpose_classification, "GATE_TIMEOUT_S", 0.3)
    async with scratch_schema(PG_DSN, Base.metadata, "purpose_gate") as schema:
        engine = create_async_engine(
            PG_DSN,
            connect_args={"server_settings": {"search_path": schema}},
            pool_size=POOL_SIZE,
            max_overflow=0,
            pool_timeout=POOL_TIMEOUT_S,
        )
        other = create_async_engine(
            PG_DSN, connect_args={"server_settings": {"search_path": schema}}
        )
        await assert_connected_schema(engine, schema)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        made = World(engine, other)

        async def own_session():
            async with factory() as session:
                yield session

        async def model(reader, writer):
            head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
            await reader.readexactly(int(head.split("content-length:")[1].split("\r\n")[0]))
            made.asked += 1
            await made.while_the_model_works()
            body = json.dumps(REPLY).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
            )
            await writer.drain()
            writer.close()

        path = str(tmp_path / "model")

        def client() -> AIClient:
            provider = OpenAICompatProvider(api_key="", base_url="http://model.test/v1", model="m")
            provider._client = provider._client.with_options(
                http_client=httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=path))
            )
            return AIClient(provider=provider, max_tokens=64)

        async with await asyncio.start_unix_server(model, path):
            app.dependency_overrides[get_db] = own_session
            app.dependency_overrides[get_ai_client] = client
            try:
                yield made
            finally:
                app.dependency_overrides.clear()
                await engine.dispose()
                await other.dispose()


@asynccontextmanager
async def _without_its_table(world: World):
    await world.run("ALTER TABLE ai_usage RENAME TO gone")
    yield
    await world.run("ALTER TABLE gone RENAME TO ai_usage")


@asynccontextmanager
async def _behind_a_lock(world: World):
    async with world.other.begin() as conn:
        await conn.execute(text("LOCK TABLE ai_usage IN ACCESS EXCLUSIVE MODE"))
        yield


@asynccontextmanager
async def _without_a_free_connection(world: World):
    held = [await world.engine.connect() for _ in range(POOL_SIZE)]
    checked_out = world.engine.sync_engine.pool.checkedout
    assert checked_out() == POOL_SIZE
    with pytest.MonkeyPatch.context() as patched:
        # What `classify` asserts after each answer: no connection but the test's own.
        patched.setattr(
            world.engine.sync_engine.pool, "checkedout", lambda: checked_out() - POOL_SIZE
        )
        yield
    for conn in held:
        await conn.close()


FAULTS = [_without_its_table, _behind_a_lock, _without_a_free_connection]


@pytest.mark.parametrize("fault", FAULTS, ids=lambda f: f.__name__.strip("_"))
async def test_a_database_fault_asks_no_model_however_often_it_is_met(world, fault):
    async with fault(world):
        for _ in range(10):
            status, body = await world.classify()
            assert (status, body["reason"]) == (503, "failed_before_asking")
    assert world.asked == 0
    status, body = await world.classify()
    assert (status, body["top_category"]) == (200, "qa_regression")
    assert world.asked == 1
    assert await world.booked() == [100]


async def test_a_connection_the_server_closed_asks_no_model(world):
    """The pool hands out a connection that the server has closed meanwhile."""
    assert (await world.classify())[0] == 200
    world.asked = 0
    async with world.engine.connect() as conn:
        pid = (await conn.execute(text("SELECT pg_backend_pid()"))).scalar_one()
    await world.run(f"SELECT pg_terminate_backend({pid})")
    while True:
        async with world.other.connect() as conn:
            found = await conn.execute(text(f"SELECT 1 FROM pg_stat_activity WHERE pid = {pid}"))
            if found.first() is None:
                break
    status, body = await world.classify()
    assert (status, body["reason"]) == (503, "failed_before_asking")
    assert world.asked == 0
    assert (await world.classify())[0] == 200


async def test_a_database_lost_while_the_model_works_takes_no_answer_away(world):
    """AI-QUOTA-9: the tokens cannot be booked, and the classification stands."""

    async def drop() -> None:
        await world.run("ALTER TABLE ai_usage RENAME TO gone")

    world.while_the_model_works = drop
    status, body = await world.classify()
    assert (status, body["top_category"]) == (200, "qa_regression")
    assert world.asked == 1
    await world.run("ALTER TABLE gone RENAME TO ai_usage")
    assert await world.booked() == []
