"""Postgres-live proof that two turns of one conversation take turns (AI-CONV-14).

A turn reads the conversation, asks the model for as long as it takes, and stores its
messages after the last one it read. A person can send a second question meanwhile, from
another window or after leaving the first answer, whose turn goes on (AI-STREAM-8).
SQLite, which the unit suites run on, has no row lock to show with what then happens.

The routes run as they are, each request with a session of its own, in a scratch schema.
The order is forced: the first turn is held inside its model call while the second is
sent, which is refused at once and waits for no lock. No model is called.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED).
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager

import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.conversation import AssistantConversation, AssistantMessage
from app.routes import reservation_assistant as route
from app.routes.reservation_assistant import (
    CONVERSATION_BUSY_DETAIL,
    TOO_MANY_TURNS_DETAIL,
    TURNS_PER_PERSON,
    get_reservation_seed_dep,
)
from app.services import conversation_repo
from app.services.llm_provider import ProviderResponse, StreamDone, TextBlock, Usage
from app.services.reservation_context import ReservationSeed
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.test_assistant_deep_tool_input_route import RESERVATION_ID, _post, _sse, _use

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

# The waiting requests are counted by this name, so another suite's are not.
_APPLICATION = f"assistant-turns-{uuid.uuid4().hex[:8]}"
USER, STRANGER = uuid.uuid4(), uuid.uuid4()
BUFFERED, STREAMED = "assistant", "assistant/stream"
# Pairs of turns sent at the same moment.
ROUNDS = 40


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


class _Model:
    """Answers each question with `re: <question>`; a question in `held` waits for its
    event first, and one in `failing` raises. Keeps the history each question came with."""

    def __init__(self) -> None:
        self.held: dict[str, asyncio.Event] = {}
        self.failing: set[str] = set()
        self.asked = asyncio.Queue()
        self.histories: dict[str, list[tuple[str, str]]] = {}

    async def call(self, *, messages, **_kwargs) -> ProviderResponse:
        history = [(m.role, m.content[0].text) for m in messages]
        question = history[-1][1].rpartition("<question>\n")[2].removesuffix("\n</question>")
        self.histories[question] = history
        self.asked.put_nowait(question)
        if question in self.held:
            await self.held[question].wait()
        if question in self.failing:
            raise RuntimeError("model gone")
        return ProviderResponse(
            [TextBlock(text=f"re: {question}")], "end_turn", Usage(5, 6), "scripted"
        )

    async def call_stream(self, **kwargs):
        yield StreamDone(response=await self.call(**kwargs))


class _Live:
    def __init__(self, engine, factory, model: _Model) -> None:
        self.engine, self.factory, self.model = engine, factory, model

    async def ask(self, question: str, conversation: str | None = None, *, path=BUFFERED, by=USER):
        body = {"question": question, "conversation_id": conversation}
        resp = await _post(path, by, body)
        if path == BUFFERED or resp.status_code != 200:
            return resp.status_code, resp.json()
        event, data = _sse(resp.text)[-1]
        return (200 if event == "done" else 502), data

    async def waiting(self) -> int:
        async with self.factory() as session:
            return await session.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE application_name = :name AND wait_event_type = 'Lock'"
                ),
                {"name": _APPLICATION},
            )

    async def stored(self, conversation: str) -> tuple[int, list[tuple[int, str, str]]]:
        """The turn count, and each message's position, role, and text."""
        key = uuid.UUID(conversation)
        async with self.factory() as session:
            rows = await session.scalars(
                select(AssistantMessage)
                .where(AssistantMessage.conversation_id == key)
                .order_by(AssistantMessage.position, AssistantMessage.created_at)
            )
            turns = await session.scalar(
                select(AssistantConversation.turn_count).where(AssistantConversation.id == key)
            )
            return turns, [
                (r.position, r.role.value, r.content_blocks[0]["text"]) for r in rows.all()
            ]

    @asynccontextmanager
    async def while_one_runs(self, question: str, conversation: str, path: str):
        """The first turn, held inside its model call; let go at the end of the block."""
        self.model.held[question] = asyncio.Event()
        turn = asyncio.create_task(self.ask(question, conversation, path=path))
        assert await asyncio.wait_for(self.model.asked.get(), 10) == question
        try:
            yield turn
        finally:
            self.model.held[question].set()


@pytest.fixture
async def live(monkeypatch):
    monkeypatch.setattr(settings, "ai_api_key", "sk-ant-fake")
    async with scratch_schema(PG_DSN, Base.metadata, "assistant") as schema:
        engine = create_async_engine(
            PG_DSN,
            connect_args={
                "server_settings": {"search_path": schema, "application_name": _APPLICATION}
            },
            pool_size=8,
        )
        await assert_connected_schema(engine, schema)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async def own_session():
            async with factory() as session:
                yield session

        async def gather() -> ReservationSeed:
            return ReservationSeed(reservation={"id": str(RESERVATION_ID)})

        model = _Model()
        _use(model)
        app.dependency_overrides[get_db] = own_session
        app.dependency_overrides[get_reservation_seed_dep] = lambda: gather
        try:
            yield _Live(engine, factory, model)
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()


async def _begun(live: _Live) -> str:
    code, body = await live.ask("zero")
    assert code == 200, body
    assert await live.model.asked.get() == "zero"
    return body["conversation_id"]


def _whole(turns: int, *questions: str) -> tuple[int, list[tuple[int, str, str]]]:
    """A stored conversation of these questions after the first, each with its answer."""
    messages = [("ASSISTANT", "re: zero")]
    for question in questions:
        messages += [("USER", question), ("ASSISTANT", f"re: {question}")]
    return turns, [(n, role, words) for n, (role, words) in enumerate(messages, start=1)]


def _after_the_seed(stored):
    turns, messages = stored
    return turns, messages[1:]


@pytest.mark.parametrize("first", [BUFFERED, STREAMED])
@pytest.mark.parametrize("second", [BUFFERED, STREAMED])
async def test_a_question_sent_while_another_is_answered_is_refused_and_later_sees_the_whole_turn(
    live, first, second
):
    conversation = await _begun(live)
    async with live.while_one_runs("one", conversation, first) as one:
        for _ in range(3):
            refused = await asyncio.wait_for(live.ask("two", conversation, path=second), 5)
            assert refused == (429, {"detail": CONVERSATION_BUSY_DETAIL})
        assert await live.waiting() == 0
        assert live.model.asked.empty()
    assert (await one)[0] == 200
    assert (await live.ask("two", conversation, path=second))[0] == 200
    assert _after_the_seed(await live.stored(conversation)) == _whole(3, "one", "two")
    assert live.model.histories["two"][1:] == [
        ("assistant", "re: zero"),
        ("user", "one"),
        ("assistant", "re: one"),
        ("user", "two"),
    ]


async def test_a_question_after_a_turn_that_failed_sees_nothing_of_it(live):
    conversation = await _begun(live)
    live.model.failing.add("one")
    async with live.while_one_runs("one", conversation, BUFFERED) as one:
        assert (await live.ask("two", conversation))[0] == 429
    assert (await one)[0] == 502
    assert (await live.ask("two", conversation))[0] == 200
    assert _after_the_seed(await live.stored(conversation)) == _whole(2, "two")


async def test_a_conversation_that_is_not_the_askers_is_refused_without_waiting(live):
    conversation = await _begun(live)
    async with live.while_one_runs("one", conversation, BUFFERED) as one:
        code, _ = await asyncio.wait_for(live.ask("two", conversation, by=STRANGER), 5)
        assert code == 404
    assert (await one)[0] == 200


async def test_turns_of_other_conversations_do_not_wait(live):
    conversation, other = await _begun(live), await _begun(live)
    async with live.while_one_runs("one", conversation, STREAMED) as one:
        assert (await asyncio.wait_for(live.ask("two", other), 5))[0] == 200
    assert (await one)[0] == 200


@pytest.mark.parametrize("fails", [False, True])
async def test_the_sweeper_passes_over_an_idle_conversation_whose_turn_runs(live, fails):
    """It deletes the other idle one and holds no lock after, so a question there gets its
    404. The turn is stored whole; one that failed leaves the conversation as idle as it
    was, for the next cycle."""
    other, conversation = await _begun(live), await _begun(live)
    async with live.engine.begin() as conn:
        await conn.execute(
            text("UPDATE assistant_conversations SET last_used_at = now() - interval '2 days'")
        )

    async def sweep() -> int:
        async with live.factory() as session:
            return await conversation_repo.expire_idle(session, ttl_hours=24)

    if fails:
        live.model.failing.add("one")
    async with live.while_one_runs("one", conversation, STREAMED) as one:
        assert await asyncio.wait_for(sweep(), 5) == 1
        code, body = await live.ask("two", other)
        assert (code, body) == (404, {"detail": "Conversation not found"})
    assert (await one)[0] == (502 if fails else 200)
    assert await sweep() == int(fails)
    if not fails:
        assert _after_the_seed(await live.stored(conversation)) == _whole(2, "one")


async def test_pairs_of_turns_at_the_same_moment_leave_whole_conversations(live):
    """Of two at once, one may be refused; what is stored is every answered question,
    each followed by its own answer."""
    conversation = await _begun(live)
    turns = 1
    for n in range(ROUNDS):
        pair = [f"{n}a", f"{n}b"]
        paths = (BUFFERED, STREAMED) if n % 2 else (STREAMED, BUFFERED)
        ends = await asyncio.gather(
            *(live.ask(q, conversation, path=p) for q, p in zip(pair, paths))
        )
        codes = [code for code, _ in ends]
        assert sorted(codes) in ([200, 200], [200, 429])
        answered = {q for q, code in zip(pair, codes) if code == 200}
        turns += len(answered)
        # What was evicted is evicted whole; what is left is question and answer in turn.
        count, messages = await live.stored(conversation)
        assert count == turns
        assert [position for position, _, _ in messages] == sorted({p for p, _, _ in messages})
        last = messages[-2 * len(answered) :]
        assert [role for _, role, _ in last] == ["USER", "ASSISTANT"] * len(answered)
        assert {words for _, role, words in last if role == "USER"} == answered
        for (_, _, question), (_, _, answer) in zip(last[::2], last[1::2]):
            assert answer == f"re: {question}"


@pytest.mark.parametrize("path", [BUFFERED, STREAMED])
async def test_a_person_has_a_bounded_number_of_turns_running(live, path):
    """AI-STREAM-9: over the bound a question is refused before it takes a connection; a
    turn that ended, whatever ended it, and one that could not begin give the place back."""
    running = [f"held {n}" for n in range(TURNS_PER_PERSON)]
    for question in running:
        live.model.held[question] = asyncio.Event()
    turns = [asyncio.create_task(live.ask(q, path=path)) for q in running]
    for _ in running:
        await asyncio.wait_for(live.model.asked.get(), 10)

    for _ in range(3):
        refused = await asyncio.wait_for(live.ask("over", path=path), 5)
        assert refused == (429, {"detail": TOO_MANY_TURNS_DETAIL})
    assert live.engine.pool.checkedout() == TURNS_PER_PERSON
    assert (await asyncio.wait_for(live.ask("another", path=path, by=STRANGER), 5))[0] == 200

    live.model.failing.add(running[0])
    live.model.held[running[0]].set()
    assert (await turns[0])[0] == 502
    # A question that cannot begin keeps no place.
    for _ in range(TURNS_PER_PERSON):
        assert (await live.ask("lost", str(uuid.uuid4()), path=path))[0] == 404
    assert (await asyncio.wait_for(live.ask("next", path=path), 5))[0] == 200
    for question in running:
        live.model.held[question].set()
    assert [code for code, _ in await asyncio.gather(*turns)] == [502, 200, 200]
    assert not route._TURNS_OF


async def test_of_questions_at_the_same_moment_only_the_free_places_begin(live):
    """With one place left, of two questions at once one begins; of five at once with no
    turn running, three do."""
    for n in range(ROUNDS):
        for before, asked in ((TURNS_PER_PERSON - 1, 2), (0, TURNS_PER_PERSON + 2)):
            names = [f"{n}.{before}.{i}" for i in range(before + asked)]
            live.model.held.update((name, asyncio.Event()) for name in names)
            paths = [(BUFFERED, STREAMED)[(n + i) % 2] for i in range(len(names))]
            asks = [live.ask(q, path=p) for q, p in zip(names, paths)]
            turns = [asyncio.create_task(ask) for ask in asks[:before]]
            for _ in range(before):
                await asyncio.wait_for(live.model.asked.get(), 10)
            turns += [asyncio.create_task(ask) for ask in asks[before:]]
            for _ in range(TURNS_PER_PERSON - before):
                await asyncio.wait_for(live.model.asked.get(), 10)
            for name in names:
                live.model.held[name].set()
            codes = sorted(code for code, _ in await asyncio.gather(*turns))
            over = before + asked - TURNS_PER_PERSON
            assert codes == [200] * TURNS_PER_PERSON + [429] * over
            assert live.model.asked.empty() and not route._TURNS_OF


async def test_tokens_that_postgresql_refuses_to_book_leave_the_turn_and_its_answer(
    live, monkeypatch
):
    """AI-QUOTA-9 with the database's own error: the failed statement aborts its
    transaction, and the session is good for the rest of the request."""
    monkeypatch.setattr(settings, "ai_daily_token_quota", 1000)
    conversation = await _begun(live)
    async with live.engine.begin() as conn:
        await conn.execute(text("ALTER TABLE ai_usage ADD CHECK (output_tokens < 7)"))
    for path, question in ((BUFFERED, "one"), (STREAMED, "two")):
        code, body = await live.ask(question, conversation, path=path)
        assert (code, body["answer"]) == (200, f"re: {question}")
    assert _after_the_seed(await live.stored(conversation)) == _whole(3, "one", "two")
