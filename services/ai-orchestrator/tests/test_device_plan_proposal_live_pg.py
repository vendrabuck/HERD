"""Postgres-live proofs of a proposed template (ADR 0020, issue #2622): whatever the model and
the page do, a proposal writes its tokens and no other row; no connection is held while the
model works; a request the page gives up is paid for; and two proposals of one person are
counted one by one, in either order and at the same moment.

SQLite, which the unit suites run on, is one connection for all, so it can show none of it.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED).
"""

from __future__ import annotations

import asyncio
import json
import socket

import pytest
import respx
import uvicorn
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.services.llm_provider import AIError, Usage
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._plan_world import ADMIN, headers, make_world
from tests._proposals import full

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

PATH = "/admin/plans/template/proposal"
POOL_SIZE = 3
ROUNDS = 50
# What one answer of the scripted model costs.
TOKENS = 1000


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def world(monkeypatch):
    monkeypatch.setattr(settings, "ai_daily_token_quota", 10**9)
    async with scratch_schema(PG_DSN, Base.metadata, "template_proposal") as schema:
        engine = create_async_engine(
            PG_DSN,
            connect_args={"server_settings": {"search_path": schema}},
            pool_size=POOL_SIZE,
            max_overflow=0,
            pool_timeout=5,
        )
        await assert_connected_schema(engine, schema)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async def own_session():
            async with factory() as session:
                yield session

        with respx.mock(assert_all_called=False) as router:
            made = make_world(monkeypatch, router)
            made.held = lambda: engine.sync_engine.pool.checkedout()
            made.factory = factory
            app.dependency_overrides[get_db] = own_session
            async with made.client:
                try:
                    await made.plan()
                    made.model.calls.clear()
                    made.model.answer = full()
                    before, asked = await _rows(made), router.calls.call_count
                    before.pop("ai_usage")
                    yield made
                    after = await _rows(made)
                    after.pop("ai_usage")
                    assert after == before and len(after["device_plans"]) == 1
                    assert router.calls.call_count == asked
                finally:
                    app.dependency_overrides.clear()
                    await engine.dispose()


async def _rows(world) -> dict[str, list[dict]]:
    async with world.factory() as db:
        return {
            table.name: [dict(row) for row in (await db.execute(select(table))).mappings()]
            for table in Base.metadata.sorted_tables
        }


async def _booked(world) -> int:
    """Without what the plan made before the test cost."""
    [row] = (await _rows(world))["ai_usage"]
    assert row["user_id"] == ADMIN
    return row["input_tokens"] + row["output_tokens"] - TOKENS


async def _propose(world, text: str = "Arista 7050"):
    return await world.client.post(PATH, json={"text": text}, headers=headers())


async def test_no_connection_is_held_while_the_model_works(world):
    held = []

    async def during():
        held.append(world.held())

    world.model.during = during
    assert (await _propose(world)).status_code == 200
    world.model.answer = AIError("x", usage=Usage(3, 4))
    assert (await _propose(world)).status_code == 502
    assert held == [0, 0]
    assert await _booked(world) == TOKENS + 7


async def test_many_proposals_at_once_leave_the_pool_to_others(world):
    everyone_asked, let_go = asyncio.Event(), asyncio.Event()

    async def wait():
        if len(world.model.calls) == 30:
            everyone_asked.set()
        await let_go.wait()

    world.model.during = wait
    proposals = [asyncio.create_task(_propose(world)) for _ in range(30)]
    await asyncio.wait_for(everyone_asked.wait(), 30)
    quota = await asyncio.wait_for(world.client.get("/quota", headers=headers()), 5)
    assert quota.status_code == 200
    let_go.set()
    assert {resp.status_code for resp in await asyncio.gather(*proposals)} == {200}
    assert await _booked(world) == 30 * TOKENS


@pytest.mark.parametrize("second_asks", ["before the first is booked", "after"])
async def test_two_proposals_with_room_for_one(world, monkeypatch, second_asks):
    """The quota counts what was spent and predicts nothing (AI-QUOTA-2): a second one that
    is asked for while the first still waits is answered too, and both are booked. One asked
    for after the first has ended is refused before the model."""
    monkeypatch.setattr(settings, "ai_daily_token_quota", TOKENS + 1)
    first_asked, let_go = asyncio.Event(), asyncio.Event()

    async def wait():
        if len(world.model.calls) == 1:
            first_asked.set()
            await let_go.wait()

    world.model.during = wait
    first = asyncio.create_task(_propose(world))
    await asyncio.wait_for(first_asked.wait(), 10)
    if second_asks == "after":
        let_go.set()
        assert (await first).status_code == 200
        second = await _propose(world)
        assert (second.status_code, second.json()["detail"]["used"]) == (429, 2 * TOKENS)
        assert (len(world.model.calls), await _booked(world)) == (1, TOKENS)
    else:
        second = await _propose(world)
        assert await _booked(world) == TOKENS
        let_go.set()
        assert [(await first).status_code, second.status_code] == [200, 200]
        assert (len(world.model.calls), await _booked(world)) == (2, 2 * TOKENS)
        assert (await _propose(world)).status_code == 429


async def test_proposals_at_the_same_moment_book_each_answer_once(world, monkeypatch):
    """Whichever of them the quota lets through, there is one booking for each answer."""
    for number in range(ROUNDS):
        spent, asked = TOKENS + await _booked(world), len(world.model.calls)
        monkeypatch.setattr(settings, "ai_daily_token_quota", spent + 1)
        answers = [r.status_code for r in await asyncio.gather(*(_propose(world) for _ in "ab"))]
        assert set(answers) <= {200, 429} and 200 in answers, number
        answered = answers.count(200)
        assert len(world.model.calls) == asked + answered
        assert TOKENS + await _booked(world) == spent + answered * TOKENS


async def test_a_page_that_goes_away_still_pays_for_what_the_model_wrote(world, tmp_path):
    """Over a real connection, which the page closes while the model works: the request runs to
    its end, its tokens are booked, and nothing else is left of it."""
    asked, let_go = asyncio.Event(), asyncio.Event()

    async def wait():
        asked.set()
        await let_go.wait()

    world.model.during = wait
    listening = socket.socket(socket.AF_UNIX)
    listening.bind(str(tmp_path / "service"))
    listening.listen()
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="critical", ws="none"))
    serving = asyncio.create_task(server.serve(sockets=[listening]))
    try:
        _reader, writer = await asyncio.open_unix_connection(listening.getsockname())
        body = json.dumps({"text": "Arista 7050"})
        lines = [f"POST {PATH} HTTP/1.1", "Host: x", "Content-Type: application/json"]
        lines += [f"{key}: {value}" for key, value in headers().items()]
        writer.write("\r\n".join([*lines, f"Content-Length: {len(body)}", "", body]).encode())
        await writer.drain()
        await asyncio.wait_for(asked.wait(), 10)
        writer.close()
        await writer.wait_closed()
        await asyncio.sleep(0.1)
        assert await _booked(world) == 0
        let_go.set()
        async with asyncio.timeout(10):
            while not await _booked(world):
                await asyncio.sleep(0.02)
    finally:
        let_go.set()
        server.should_exit = True
        await asyncio.wait_for(serving, 10)
    assert await _booked(world) == TOKENS
