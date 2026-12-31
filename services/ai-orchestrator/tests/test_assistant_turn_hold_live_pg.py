"""Postgres-live proof of what keeps the turns of one conversation apart while none of them
is in a transaction (AI-CONV-6, AI-CONV-14, AI-POOL-1, issue #2557).

A turn waits for the model with no connection; its conversation is held by two columns of
its row, and the hold ends by itself. The tests ask what the row lock of before gave for
nothing: that the hold goes with a process that is killed, that of two who want the
conversation one gets it, and that a turn which outlived its hold writes nothing over a
later one. The routes and functions run as they are, in a scratch schema; no model is
called.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED).
"""

from __future__ import annotations

import asyncio
import random
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from app.config import settings
from app.main import app
from app.models.conversation import AssistantConversation, AssistantMessage
from app.routes import reservation_assistant as route
from app.routes.reservation_assistant import CONVERSATION_BUSY_DETAIL, get_reservation_seed_dep
from app.services import conversation_repo, conversation_turn, purpose_signals, usage_repo
from app.services.ai_client import TurnSegment
from app.services.llm_provider import TextBlock, Usage
from app.services.reservation_context import ReservationSeed
from herd_common.pg_live_suite import pg_live_target
from herd_common.read_transaction import end_read_transaction
from sqlalchemy import event, func, select, text, update

from tests._turn_child import HELD, HOLD_SECONDS, STEPS
from tests.test_assistant_deep_tool_input_route import RESERVATION_ID
from tests.test_assistant_turns_of_one_conversation_live_pg import (  # noqa: F401  (fixture)
    _APPLICATION,
    BUFFERED,
    STREAMED,
    USER,
    _after_the_seed,
    _begun,
    _whole,
    live,
)

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

SERVICE = Path(__file__).resolve().parent.parent
# Of each race. Every round is a conversation of its own.
ROUNDS = 100
BUSY = (429, {"detail": CONVERSATION_BUSY_DETAIL})


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


async def _in_a_transaction(live) -> int:  # noqa: F811
    """How many of the service's sessions the database has in a transaction now."""
    async with live.factory() as session:
        return await session.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE application_name = :name "
                "AND xact_start IS NOT NULL AND pid <> pg_backend_pid()"
            ),
            {"name": _APPLICATION},
        )


# --- Nothing is held while a turn waits ------------------------------------------------


@pytest.mark.parametrize("path", [BUFFERED, STREAMED])
@pytest.mark.parametrize("quota", [0, 1_000_000])
async def test_no_session_is_in_a_transaction_while_a_turn_waits(live, monkeypatch, path, quota):  # noqa: F811
    monkeypatch.setattr(settings, "ai_daily_token_quota", quota)
    begun = await _begun(live)
    for conversation in (None, begun):
        live.model.held["one"] = asyncio.Event()
        turn = asyncio.create_task(live.ask("one", conversation, path=path))
        assert await asyncio.wait_for(live.model.asked.get(), 10) == "one"
        assert live.engine.pool.checkedout() == 0
        assert await _in_a_transaction(live) == 0
        live.model.held["one"].set()
        assert (await turn)[0] == 200


async def test_no_session_is_in_a_transaction_while_the_first_question_waits_for_its_seed(
    live,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(settings, "ai_daily_token_quota", 1_000_000)
    asked, answered = asyncio.Event(), asyncio.Event()

    async def gather() -> ReservationSeed:
        asked.set()
        await answered.wait()
        return ReservationSeed(reservation={"id": str(RESERVATION_ID)})

    app.dependency_overrides[get_reservation_seed_dep] = lambda: gather
    turn = asyncio.create_task(live.ask("one"))
    await asyncio.wait_for(asked.wait(), 10)
    assert await _in_a_transaction(live) == 0
    answered.set()
    assert (await turn)[0] == 200


async def test_a_transcript_read_that_loses_its_connection_costs_only_its_signal(
    live,  # noqa: F811
    monkeypatch,
):
    """What the failed read leaves is rolled back, so ending the transaction before the
    model is asked does not fail the classification."""
    monkeypatch.setattr(settings, "ai_purpose_include_transcripts", True)

    async def cut(db, _reservation_id):
        await db.execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))

    monkeypatch.setattr(purpose_signals, "_gather_transcripts_block", cut)
    async with live.factory() as db:
        block, used = await purpose_signals.gather_internal_signals(
            db,
            reservation_id=RESERVATION_ID,
            purpose="lab",
            device_ids=[],
            dynamic_requests=None,
            start_time=datetime(2026, 1, 1, tzinfo=UTC),
            end_time=datetime(2026, 1, 2, tzinfo=UTC),
            status="COMPLETED",
        )
        assert "lab" in block and purpose_signals.SIGNAL_TRANSCRIPTS not in used
        await end_read_transaction(db)
        assert await db.scalar(select(func.count()).select_from(AssistantMessage)) == 0


# --- The process of a turn is killed ---------------------------------------------------


@pytest.mark.parametrize("step", STEPS)
async def test_a_killed_process_leaves_a_whole_turn_or_none_and_its_hold_ends(live, step):  # noqa: F811
    conversation = await _begun(live)
    async with live.engine.connect() as conn:
        schema = await conn.scalar(text("SELECT current_schema()"))
    child = await asyncio.create_subprocess_exec(
        *(sys.executable, "-m", "tests._turn_child"),
        *(PG_DSN, schema, str(USER), conversation, step),
        cwd=SERVICE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(60):
            while (line := await child.stdout.readline()) != f"at {step}\n".encode():
                assert line, "the child ended before the step"
    finally:
        child.kill()
        await child.wait()
    async with asyncio.timeout(20):
        while await _sessions_of(live, f"child-{schema}"):
            await asyncio.sleep(0.02)

    stored = ["killed"] if step == "stored" else []
    assert _after_the_seed(await live.stored(conversation)) == _whole(1 + len(stored), *stored)
    if step in HELD:
        assert await live.ask("next", conversation) == BUSY
        await asyncio.sleep(HOLD_SECONDS)
    assert (await live.ask("next", conversation))[0] == 200
    whole = _whole(2 + len(stored), *stored, "next")
    assert _after_the_seed(await live.stored(conversation)) == whole


async def _sessions_of(live, application: str) -> int:  # noqa: F811
    async with live.factory() as session:
        return await session.scalar(
            text("SELECT count(*) FROM pg_stat_activity WHERE application_name = :name"),
            {"name": application},
        )


async def test_a_hold_lasts_as_long_as_its_turn_may(live, monkeypatch):  # noqa: F811
    """The loop's deadline and the end's margin, by the database's clock. A turn that
    ended holds nothing, whatever ended it."""
    monkeypatch.setattr(settings, "assistant_overall_deadline_s", 20.0)
    conversation = await _begun(live)
    left = select(AssistantConversation.turn_held_until - func.now())
    for question, code in (("one", 200), ("two", 502)):
        if code == 502:
            live.model.failing.add(question)
        async with live.while_one_runs(question, conversation, BUFFERED) as turn:
            async with live.factory() as session:
                assert timedelta(seconds=60) < await session.scalar(left) <= timedelta(seconds=65)
        assert (await turn)[0] == code
        async with live.factory() as session:
            row = await session.get(AssistantConversation, uuid.UUID(conversation))
            assert (row.turn_id, row.turn_held_until) == (None, None)


@pytest.mark.parametrize("ahead", [timedelta(hours=1), -timedelta(hours=1)])
async def test_a_hold_is_written_and_judged_by_the_databases_clock(live, ahead):  # noqa: F811
    """The clocks of the database and of this process are an hour apart, either way round. A
    `now()` of the scratch schema stands before PostgreSQL's own on the search path."""
    async with live.engine.begin() as conn:
        schema = await conn.scalar(text("SELECT current_schema()"))
        await conn.execute(
            text(
                "CREATE FUNCTION now() RETURNS timestamptz LANGUAGE sql STABLE AS "
                f"$$SELECT pg_catalog.now() + interval '{ahead.total_seconds()} seconds'$$"
            )
        )

    @event.listens_for(live.engine.sync_engine, "connect")
    def _look_in_the_schema_first(connection, _record):
        cursor = connection.cursor()
        cursor.execute(f'SET search_path TO "{schema}", pg_catalog')
        cursor.close()
        connection.commit()

    await live.engine.dispose()
    conversation = await _begun(live)
    async with live.factory() as session:
        apart = await session.scalar(select(func.now())) - datetime.now(UTC)
        assert abs(apart - ahead) < timedelta(minutes=1)
    async with live.while_one_runs("one", conversation, BUFFERED) as turn:
        assert await live.ask("two", conversation) == BUSY
        await _set_hold(live, conversation, -1)
        assert (await live.ask("three", conversation))[0] == 200
    assert (await turn)[0] == 502


async def test_a_start_of_the_service_ends_the_holds_of_the_process_before(live):  # noqa: F811
    """And costs a turn that does still run, in another process, nothing by itself."""
    lost, runs = await _a_new_one(live), await _a_new_one(live)
    await _set_hold(live, lost, 60)
    turn = await _open(live, runs, "one")
    async with live.factory() as db:
        await conversation_turn.end_holds_of_before(db)
    assert (await live.ask("next", lost))[0] == 200
    assert await _store(live, turn) == "stored"
    await _whole_after(live, runs, "one")


# --- Two who want one conversation -----------------------------------------------------


async def _a_new_one(live) -> str:  # noqa: F811
    live.model.asked = asyncio.Queue()
    return await _begun(live)


async def _in_some_order(n: int, one, other):
    """Both, one after the other in every fourth round each way round, whatever the host's
    speed, and otherwise at the same moment."""
    if n % 4 == 0:
        return await one, await other
    if n % 4 == 1:
        ended = await other
        return await one, ended

    async def soon(doing):
        await asyncio.sleep(random.uniform(0, 0.006))
        return await doing

    return await asyncio.gather(soon(one), soon(other))


async def _set_hold(live, conversation: str, ends_in: float) -> None:  # noqa: F811
    """As a turn that took the conversation and is gone left it."""
    async with live.engine.begin() as conn:
        await conn.execute(
            update(AssistantConversation)
            .where(AssistantConversation.id == uuid.UUID(conversation))
            .values(turn_id=uuid.uuid4(), turn_held_until=func.now() + timedelta(seconds=ends_in))
        )


async def _open(live, conversation: str, question: str):  # noqa: F811
    async with live.factory() as db:
        return await conversation_turn.open_later(
            db,
            user_id=USER,
            reservation_id=RESERVATION_ID,
            conversation_id=uuid.UUID(conversation),
            question=question,
        )


async def _store(live, turn) -> str:  # noqa: F811
    segment = TurnSegment(assistant_blocks=[TextBlock(text=f"re: {turn.question}")])
    async with live.factory() as db:
        try:
            await conversation_turn.store(db, turn, [segment])
            return "stored"
        except conversation_turn.HoldLostError:
            return "lost"


async def _whole_after(live, conversation: str, *questions: str) -> None:  # noqa: F811
    stored = _after_the_seed(await live.stored(conversation))
    assert stored == _whole(1 + len(questions), *questions)


async def test_of_two_questions_after_a_killed_turn_one_is_answered(live):  # noqa: F811
    """Sent at the same moment, a while after the dead turn's hold ended, while it still
    lasts, when neither is answered, and in the milliseconds around its end."""
    for n in range(ROUNDS):
        conversation = await _a_new_one(live)
        ends_in = {0: -1, 1: 60}.get(n % 4, random.uniform(-0.01, 0.01))
        await _set_hold(live, conversation, ends_in)
        ends = await asyncio.gather(*(live.ask(q, conversation) for q in ("a", "b")))
        got = [q for q, end in zip("ab", ends) if end[0] == 200]
        assert all(end == BUSY for q, end in zip("ab", ends) if q not in got)
        assert got if n % 4 == 0 else not (n % 4 == 1 and got)
        if len(got) == 2:  # one after the other: the second read the first's answer
            _, messages = await live.stored(conversation)
            got = [words for _, role, words in messages[1:] if role == "USER"]
            assert ("assistant", f"re: {got[0]}") in live.model.histories[got[1]]
        await _whole_after(live, conversation, *got)


async def test_a_turn_that_outlived_its_hold_never_writes_over_a_later_one(live):  # noqa: F811
    """The end of a turn and the question that takes its conversation, at the same moment:
    the later turn has read the earlier answer, or the earlier turn writes nothing."""
    ways = {"stored": 0, "lost": 0}
    for n in range(ROUNDS):
        conversation = await _a_new_one(live)
        early = await _open(live, conversation, "early")
        await _end_the_hold(live, conversation)

        async def later() -> bool:
            """Asked again while it is refused; whether it read the early answer."""
            while True:
                try:
                    turn = await _open(live, conversation, "later")
                    break
                except conversation_repo.ConversationBusyError:
                    await asyncio.sleep(0)
            assert await _store(live, turn) == "stored"
            return "re: early" in [m.content[0].text for m in turn.messages]

        end, read = await _in_some_order(n, _store(live, early), later())
        assert read == (end == "stored")
        ways[end] += 1
        await _whole_after(live, conversation, *(["early"] if read else []), "later")
    assert min(ways.values()) >= ROUNDS // 4, ways


async def _end_the_hold(live, conversation: str) -> None:  # noqa: F811
    async with live.engine.begin() as conn:
        await conn.execute(
            update(AssistantConversation)
            .where(AssistantConversation.id == uuid.UUID(conversation))
            .values(turn_held_until=func.now() - timedelta(seconds=1))
        )


async def test_a_question_that_meets_a_row_lock_waits_for_nothing(live):  # noqa: F811
    """As beside the sweeper's delete: waiting would be done on a pooled connection."""
    conversation = await _begun(live)
    async with live.engine.begin() as conn:
        await conn.execute(text("SELECT 1 FROM assistant_conversations FOR UPDATE"))
        assert await asyncio.wait_for(live.ask("next", conversation), 5) == BUSY
    assert (await live.ask("next", conversation))[0] == 200


async def test_a_refused_question_leaves_no_lock_while_it_is_told(live):  # noqa: F811
    """The refusal is sent before the request's session is closed, and the turn that holds
    the conversation can end meanwhile."""
    conversation = await _begun(live)
    await _set_hold(live, conversation, 60)
    for key, refusal in ((conversation, conversation_repo.ConversationBusyError), (None, None)):
        async with live.factory() as db:
            asked = conversation_turn.open_later(
                db,
                user_id=USER,
                reservation_id=RESERVATION_ID,
                conversation_id=uuid.UUID(key) if key else uuid.uuid4(),
                question="next",
            )
            if refusal:
                with pytest.raises(refusal):
                    await asked
            else:
                assert await asked is None
            assert not db.in_transaction()


async def test_a_hold_that_cannot_be_ended_still_leaves_the_tokens_booked(
    live,  # noqa: F811
    monkeypatch,
    caplog,
):
    """The database refuses the statement, which aborts its transaction; the tokens the
    failed turn spent are recorded all the same (AI-QUOTA-5)."""
    monkeypatch.setattr(settings, "ai_daily_token_quota", 1_000_000)
    conversation = await _begun(live)
    opened = await _open(live, conversation, "one")
    async with live.engine.begin() as conn:
        await conn.execute(
            text("ALTER TABLE assistant_conversations ADD CHECK (turn_id IS NOT NULL) NOT VALID")
        )
    async with live.factory() as db:
        before = await usage_repo.get_today_total(db, USER)
        turn = route._Turn(opened, None, "token", db, "ai_assistant", usage=Usage(5, 6))
        await route._discard_turn(turn)
        assert await usage_repo.get_today_total(db, USER) == before + 11
        assert (await db.get(AssistantConversation, uuid.UUID(conversation))).turn_id == opened.hold
    (line,) = [r for r in caplog.records if r.getMessage() == "ai_conversation_hold_not_ended"]
    assert (line.error_class, line.conversation_id) == ("IntegrityError", conversation)


async def test_a_turn_that_outlived_its_hold_is_stored_while_nobody_took_its_place(live):  # noqa: F811
    conversation = await _begun(live)
    async with live.while_one_runs("one", conversation, BUFFERED) as turn:
        await _end_the_hold(live, conversation)
    assert (await turn)[0] == 200
    await _whole_after(live, conversation, "one")


# --- A turn beside the delete of its conversation ----------------------------------------


@pytest.mark.parametrize("at", ["its question", "its end"])
async def test_a_turn_beside_the_sweepers_delete_is_whole_or_not_there(live, at):  # noqa: F811
    """At its question the conversation is idle and free; at its end its hold is over."""
    kept = 0
    for n in range(ROUNDS):
        conversation = await _a_new_one(live)
        early = await _open(live, conversation, "one") if at == "its end" else None
        if early:
            await _end_the_hold(live, conversation)
        async with live.engine.begin() as conn:
            await conn.execute(
                text("UPDATE assistant_conversations SET last_used_at = now() - interval '2 days'")
            )

        async def sweep() -> int:
            async with live.factory() as session:
                return await conversation_repo.expire_idle(session, ttl_hours=24)

        turn = _store(live, early) if early else live.ask("one", conversation)
        end, deleted = await _in_some_order(n, turn, sweep())
        if end in ("stored", "lost"):
            answered = end == "stored"
        else:
            answered = end[0] == 200
            assert answered or end in (BUSY, (404, {"detail": "Conversation not found"}))
        assert deleted == (not answered)
        kept += answered
        async with live.factory() as session:
            left = await session.scalar(select(func.count()).select_from(AssistantMessage))
        if answered:
            await _whole_after(live, conversation, "one")
        assert left == (4 if answered else 0)
        async with live.engine.begin() as conn:
            await conn.execute(text("DELETE FROM assistant_conversations"))
    assert ROUNDS // 4 <= kept <= ROUNDS - ROUNDS // 4, kept


async def test_the_sweeper_waits_for_no_locked_conversation(live):  # noqa: F811
    """One whose row another session has locked is passed over, and the others are deleted."""
    locked, free = await _a_new_one(live), await _a_new_one(live)
    async with live.engine.begin() as conn:
        await conn.execute(
            text("UPDATE assistant_conversations SET last_used_at = now() - interval '2 days'")
        )
    async with live.engine.begin() as conn:
        await conn.execute(
            select(AssistantConversation.id)
            .where(AssistantConversation.id == uuid.UUID(locked))
            .with_for_update()
        )
        async with live.factory() as session:
            sweep = conversation_repo.expire_idle(session, ttl_hours=24)
            assert await asyncio.wait_for(sweep, 5) == 1
    async with live.factory() as session:
        assert await session.get(AssistantConversation, uuid.UUID(locked))
        assert await session.get(AssistantConversation, uuid.UUID(free)) is None
