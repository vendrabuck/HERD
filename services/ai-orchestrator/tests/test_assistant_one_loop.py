"""The assistant's one tool loop, through each way it is run (AI-LOOP-1 to AI-LOOP-5,
AI-LOOP-8, AI-PROV-9, AI-TURN-4 to AI-TURN-9, AI-STREAM-2 to AI-STREAM-6, AI-QUOTA-5).

What the buffered and the streamed turn share is asserted on both, and where they differ
(the names of their log lines, their frames, the words of a provider's failure) each side is
written out, so a change to the loop cannot move one toward the other unseen.

Three ways: `buffered` (the buffered route's method), `streamed` (a provider with
`call_stream`), and `plain` (the streaming method over a provider without it). No model is
called: the provider answers a list.
"""

import asyncio
import contextlib
import logging
import uuid

import pytest
from app.config import settings
from app.database import Base, engine
from app.main import app
from app.models.ai_usage import AIUsage
from app.models.conversation import AssistantMessage, MessageRole
from app.routes import reservation_assistant as route
from app.services import conversation_repo
from app.services.ai_client import (
    CLOSING_CALL_NUDGE,
    INCOMPLETE_AFTER_TOOLS_ANSWER,
    NO_SUMMARY_FALLBACK_ANSWER,
    RESERVATION_ASSISTANT_WRITE_TOOLS_PROMPT,
    AIClient,
    AIError,
    AIProviderUnavailableError,
    AssistantDone,
    AssistantStatus,
    AssistantToken,
    TurnSegment,
)
from app.services.llm_provider import (
    Message,
    ProviderResponse,
    StreamDone,
    TextBlock,
    TextDelta,
    ToolChoiceAuto,
    ToolChoiceNone,
    ToolResultBlock,
    ToolUseBlock,
    Usage,
)
from app.services.tools import ToolCallRecord, ToolDispatcher, get_active_tool_definitions
from herd_common.logging import RESERVED_LOG_RECORD_ATTRS
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_assistant_deep_tool_input_route import (
    RESERVATION_ID,
    _post,
    _Session,
    _sse,
    _stored,
    _use,
)
from tests.test_assistant_unknown_write_route import (  # noqa: F401  (`clock` is a fixture)
    ANSWER,
    DEADLINE,
    _Inventory,
    _Script,
    clock,
    turn,
)
from tests.test_tools_peer_answers import CALLS

CLIENT_LOG, ROUTE_LOG = "app.services.ai_client", "app.routes.reservation_assistant"
WAYS = ("buffered", "streamed", "plain")
EVERY_WAY = pytest.mark.parametrize("way", WAYS)
BOTH_ROUTES = pytest.mark.parametrize("path", ["assistant", "assistant/stream"])


def _tool(n: int, name: str = "get_device") -> ToolUseBlock:
    return ToolUseBlock(id=f"toolu_{n}", name=name, input={"n": n})


def _reply(*blocks, stop: str = "end_turn", spent: tuple[int, ...] = (5, 6)) -> ProviderResponse:
    content = [TextBlock(text=b) if isinstance(b, str) else b for b in blocks]
    return ProviderResponse(content, stop, Usage(*spent), "scripted")


class _Provider:
    """Answers `replies` in order, an exception by raising it. Records each request, the
    messages as they were then."""

    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.requests: list[dict] = []

    def _next(self, request: dict):
        self.requests.append({**request, "messages": list(request["messages"])})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def call(self, **request) -> ProviderResponse:
        return self._next(request)


class _Streaming(_Provider):
    """Streams each reply's text blocks whole, an empty one included, then the reply;
    a reply of None is a stream that ends without one."""

    async def call_stream(self, **request):
        reply = self._next(request)
        for block in reply.content if reply else []:
            if isinstance(block, TextBlock):
                yield TextDelta(text=block.text)
        if reply:
            yield StreamDone(response=reply)


class _Dispatcher(ToolDispatcher):
    """Answers each call with its own number; an odd one is an error."""

    def __init__(self) -> None:
        super().__init__(token="t", reservation_id=RESERVATION_ID)

    async def dispatch(self, name: str, args: dict) -> dict:
        self.call_log.append(ToolCallRecord(name, "", 1))
        return {"content": f"result {args['n']}", "is_error": args["n"] % 2 == 1}


class _Run:
    """One turn of the loop on one way: its events, its result, and its provider."""

    def __init__(self, way: str, *replies, **options) -> None:
        self.way = way
        self.provider = (_Provider if way == "plain" else _Streaming)(*replies)
        self.asked = [Message(role="user", content=[TextBlock(text="q")])]
        self.options = options
        self.events: list = []
        self.result = None

    async def go(self) -> "_Run":
        client = AIClient(provider=self.provider, max_tokens=77)
        asked = {"messages": self.asked, "dispatcher": _Dispatcher(), **self.options}
        if self.way == "buffered":
            self.result = await client.answer_reservation_question_with_tools(**asked)
        else:
            async for event in client.answer_reservation_question_streaming(**asked):
                self.events.append(event)
            self.result = self.events[-1].result
        return self


def _lines(caplog, name: str) -> list[tuple[str, dict]]:
    """Each line of logger `name`: its message and its own fields."""
    return [
        (
            record.getMessage(),
            {k: v for k, v in vars(record).items() if k not in RESERVED_LOG_RECORD_ATTRS},
        )
        for record in caplog.records
        if record.name == name
    ]


# --- The loop --------------------------------------------------------------------------


@EVERY_WAY
async def test_every_request_of_a_turn_carries_the_same_settings_and_the_growing_history(way):
    narrated = _reply("Looking.", _tool(1), _tool(2), stop="tool_use")
    run = _Run(way, narrated, _reply("Done."), max_iterations=1, per_call_timeout_s=7.5)
    await run.go()

    first, closing = run.provider.requests
    active = [tool["name"] for tool in get_active_tool_definitions()]
    for request, choice in ((first, ToolChoiceAuto()), (closing, ToolChoiceNone())):
        assert [tool.name for tool in request["tools"]] == active
        assert (request["tool_choice"], request["max_tokens"]) == (choice, 77)
        assert request["timeout_s"] == 7.5
    asked = [Message(role="user", content=[TextBlock(text="q")])]
    results = [
        ToolResultBlock(tool_use_id="toolu_1", content="result 1", is_error=True),
        ToolResultBlock(tool_use_id="toolu_2", content="result 2", is_error=False),
    ]
    assert first["messages"] == asked
    assert closing["messages"] == [
        *asked,
        Message(role="assistant", content=narrated.content),
        Message(role="user", content=results),
        Message(role="user", content=[TextBlock(text=CLOSING_CALL_NUDGE)]),
    ]
    # The caller's own list is left as it was.
    assert run.asked == asked
    assert run.result.segments == [
        TurnSegment(assistant_blocks=narrated.content, tool_result_blocks=results),
        TurnSegment(assistant_blocks=[TextBlock(text="Done.")]),
    ]


@EVERY_WAY
async def test_each_loop_request_tells_the_model_of_the_write_tools_when_they_are_on(
    way, monkeypatch
):
    """And the closing request, which forbids a call, does not (AI-LOOP-3, AI-LOOP-7)."""
    monkeypatch.setattr(settings, "ai_write_tools_enabled", True)
    replies = _reply(_tool(1), stop="tool_use"), _reply("As far as I know.")
    run = await _Run(way, *replies, max_iterations=1).go()
    told = [RESERVATION_ASSISTANT_WRITE_TOOLS_PROMPT in r["system"] for r in run.provider.requests]
    assert told == [True, False]


@EVERY_WAY
async def test_a_reply_that_asks_for_tools_and_holds_no_call_ends_the_turn(way):
    run = await _Run(way, _reply("Nothing to look up.", stop="tool_use")).go()
    assert len(run.provider.requests) == 1
    assert (run.result.answer, run.result.stop_reason) == ("Nothing to look up.", "tool_use")
    assert run.result.iteration == 1


@EVERY_WAY
async def test_the_result_carries_the_turns_whole_usage_and_its_last_stop_reason(way):
    segments, usage = [], Usage()
    run = await _Run(
        way,
        _reply(_tool(1), stop="tool_use", spent=(5, 6, 1, 2)),
        _reply("Cut sho", stop="max_tokens", spent=(10, 20, 3, 4)),
        segments=segments,
        usage=usage,
    ).go()
    assert (run.result.stop_reason, run.result.iteration) == ("max_tokens", 2)
    assert run.result.usage == Usage(15, 26, 4, 6)
    # The caller's own objects, which it reads when a later failure ends the turn.
    assert run.result.usage is usage
    assert run.result.segments is segments
    assert len(segments) == 2


@EVERY_WAY
@pytest.mark.parametrize("closing_stop,ends", [("max_tokens", "max_tokens"), ("", "tool_use")])
async def test_a_turn_at_its_cap_ends_with_the_closing_replys_stop_reason_or_the_last_one(
    way, closing_stop, ends
):
    replies = _reply(_tool(1), stop="tool_use"), _reply("Closing.", stop=closing_stop)
    run = await _Run(way, *replies, max_iterations=1).go()
    assert (run.result.answer, run.result.stop_reason) == ("Closing.", ends)
    assert run.result.iteration == 1


# --- What only the streamed ways send --------------------------------------------------


async def test_a_streamed_turn_sends_its_events_in_this_order():
    """An empty delta is not sent, and only the round that streamed text is `interim`."""
    replies = (
        _reply("Looking.", "", _tool(1), stop="tool_use"),
        _reply("", _tool(2), _tool(3, "find_path"), stop="tool_use"),
        _reply("It is ", "", "up."),
    )
    run = await _Run("streamed", *replies).go()
    thinking = AssistantStatus(message="analyzing")
    assert run.events == [
        thinking,
        AssistantToken(text="Looking."),
        AssistantStatus(message="running tools", tools=["get_device"], interim=True),
        thinking,
        AssistantStatus(message="running tools", tools=["get_device", "find_path"], interim=False),
        thinking,
        AssistantToken(text="It is "),
        AssistantToken(text="up."),
        AssistantDone(result=run.result),
    ]


async def test_the_running_tools_status_is_sent_before_any_call_runs():
    """The page shows which tools run while they run, so the status never waits for them."""
    ran: list[str] = []

    class Dispatcher(_Dispatcher):
        async def dispatch(self, name: str, args: dict) -> dict:
            ran.append(name)
            return await super().dispatch(name, args)

    provider = _Streaming(_reply(_tool(1), _tool(2), stop="tool_use"), _reply("Up."))
    events = AIClient(provider=provider, max_tokens=77).answer_reservation_question_streaming(
        messages=[Message(role="user", content=[TextBlock(text="q")])], dispatcher=Dispatcher()
    )
    assert await anext(events) == AssistantStatus(message="analyzing")
    assert (await anext(events)).message == "running tools"
    assert ran == []
    assert await anext(events) == AssistantStatus(message="analyzing")
    assert ran == ["get_device", "get_device"]
    await events.aclose()


async def test_a_streamed_turn_at_its_cap_sends_the_closing_replys_text_at_once():
    replies = _reply(_tool(1), stop="tool_use"), _reply("As far ", "", "as I know.")
    run = await _Run("streamed", *replies, max_iterations=1).go()
    assert run.events[2:] == [
        AssistantToken(text="As far "),
        AssistantToken(text="as I know."),
        AssistantDone(result=run.result),
    ]


async def test_a_provider_that_cannot_stream_sends_no_status_and_the_answers_text():
    replies = _reply("Looking.", _tool(1), stop="tool_use"), _reply("It is ", "", "up.")
    run = await _Run("plain", *replies).go()
    assert run.events == [
        AssistantToken(text="It is "),
        AssistantToken(text="up."),
        AssistantDone(result=run.result),
    ]


# --- Failures --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "way,words",
    [
        ("buffered", "LLM provider call failed: ValueError: odd"),
        ("streamed", "LLM provider stream failed: ValueError: odd"),
        ("plain", "LLM provider call failed: ValueError: odd"),
    ],
)
async def test_an_error_the_provider_does_not_name_becomes_an_ai_error(way, words):
    odd = ValueError("odd")
    segments, usage = [], Usage()
    run = _Run(way, _reply(_tool(1), stop="tool_use"), odd, segments=segments, usage=usage)
    # `buffered` asks a provider that can stream for a whole reply all the same.
    with pytest.raises(AIError) as caught:
        await run.go()
    assert (type(caught.value), str(caught.value)) == (AIError, words)
    assert caught.value.__cause__ is odd
    assert (len(segments), usage) == (1, Usage(5, 6))


@EVERY_WAY
async def test_an_error_the_provider_names_is_raised_as_it_is(way):
    named = AIProviderUnavailableError("unreachable")
    with pytest.raises(AIProviderUnavailableError) as caught:
        await _Run(way, named).go()
    assert caught.value is named


async def test_a_stream_that_ends_without_a_reply_is_an_ai_error():
    with pytest.raises(AIError, match="^AI stream ended without a final message$"):
        await _Run("streamed", None).go()


# --- The loop's log lines --------------------------------------------------------------


@EVERY_WAY
async def test_the_log_lines_of_a_turn_that_reaches_its_cap(way, caplog):
    caplog.set_level(logging.INFO, logger=CLIENT_LOG)
    replies = _reply(_tool(1), _tool(2), stop="tool_use"), _reply("Closing.", stop="stop_sequence")
    await _Run(way, *replies, max_iterations=1).go()
    round_ = {
        "iteration": 1,
        "stop_reason": "tool_use",
        "input_tokens": 5,
        "output_tokens": 6,
        "tool_call_count": 2,
    }
    cap = {
        "iteration": 1,
        "max_iterations": 1,
        "closing_requests": 1,
        "final_stop_reason": "stop_sequence",
    }
    assert _lines(caplog, CLIENT_LOG) == [
        (
            "ai_assistant_stream_iteration" if way == "streamed" else "ai_assistant_iteration",
            round_,
        ),
        ("ai_assistant_iteration_cap", cap),
    ]


@EVERY_WAY
async def test_the_log_line_of_a_turn_that_ends_without_a_word(way, caplog):
    caplog.set_level(logging.WARNING, logger=CLIENT_LOG)
    replies = (
        _reply(_tool(1), stop="tool_use"),
        _reply(_tool(2, "find_path"), stop="tool_use"),
        _reply(),
    )
    run = await _Run(way, *replies).go()
    assert run.result.answer == NO_SUMMARY_FALLBACK_ANSWER
    assert _lines(caplog, CLIENT_LOG) == [
        (
            "ai_assistant_no_text_after_tools",
            {"iteration": 3, "tool_names": ["get_device", "find_path"]},
        )
    ]


# --- The routes ------------------------------------------------------------------------


@pytest.fixture(autouse=True)
async def _tables():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    app.dependency_overrides.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _booked() -> list[tuple[int, int]]:
    async with _Session() as db:
        rows = (await db.execute(select(AIUsage))).scalars()
        return [(row.input_tokens, row.output_tokens) for row in rows]


async def _messages_stored() -> int:
    async with _Session() as db:
        return len((await db.execute(select(AssistantMessage))).all())


# How a turn fails: what the script raises, the buffered answer of a turn that did nothing
# lasting, each route's log line, and the reason a turn that did is kept under.
_TEXT = "model http://10.0.0.9 said no"
_FAILURES = {
    "deadline": (
        DEADLINE,
        (504, "Assistant did not respond within 90s"),
        {"assistant": None, "assistant/stream": None},
        "timeout",
    ),
    "unreachable": (
        AIProviderUnavailableError(_TEXT),
        (503, "AI provider is unreachable"),
        {
            "assistant": f"ai_assistant_provider_unreachable: {_TEXT}",
            "assistant/stream": f"ai_assistant_stream_provider_unreachable: {_TEXT}",
        },
        "provider_unavailable",
    ),
    "ai-error": (
        AIError(_TEXT),
        (502, "Assistant call failed"),
        {"assistant": "ai_assistant_failed", "assistant/stream": "ai_assistant_stream_failed"},
        "ai_error",
    ),
    "bug": (
        None,
        (502, "Assistant call failed"),
        {
            "assistant": "ai_assistant_unexpected_error",
            "assistant/stream": "ai_assistant_stream_unexpected_error",
        },
        "ai_error",
    ),
}


class _Broken:
    """A loop with a bug: spends a reply's tokens and runs one call, then raises a class no
    branch names."""

    def __init__(self, tool: str) -> None:
        self.tool = tool

    async def _break(self, dispatcher, usage) -> None:
        usage.add(Usage(5, 5))
        await dispatcher.dispatch(self.tool, dict(CALLS[self.tool]))
        raise KeyError(_TEXT)

    async def answer_reservation_question_with_tools(self, *, dispatcher, usage, **_kwargs):
        await self._break(dispatcher, usage)

    async def answer_reservation_question_streaming(self, *, dispatcher, usage, **_kwargs):
        yield AssistantStatus(message="analyzing")
        await self._break(dispatcher, usage)


def _failing(failure: str, tool: str, clock):  # noqa: F811
    """A loop that runs one call of `tool`, spends (5, 5), and fails."""
    if failure == "bug":
        return _Broken(tool)
    return _Script([tool], end=_FAILURES[failure][0], clock=clock)


def _failure_line(failure: str, path: str) -> list[tuple[str, dict]]:
    line = _FAILURES[failure][2][path]
    own = {}
    if failure == "bug":
        own = {"reservation_id": str(RESERVATION_ID), "error_class": "KeyError"}
    return [] if line is None else [(line, own)]


@BOTH_ROUTES
@pytest.mark.parametrize("failure", _FAILURES)
async def test_a_failed_turn_leaves_no_row_books_its_tokens_and_logs_one_line(
    turn,  # noqa: F811
    clock,  # noqa: F811
    monkeypatch,
    caplog,
    path,
    failure,
):
    """With the quota on: booking the tokens commits, so the turn must be rolled back
    first or that commit would store a user message with no answer."""
    monkeypatch.setattr(settings, "ai_daily_token_quota", 1000)
    caplog.set_level(logging.INFO, logger=ROUTE_LOG)
    status, detail = _FAILURES[failure][1]

    code, body = await turn(path, _failing(failure, "get_device", clock), _Inventory(clock))
    assert body == {"detail": detail}
    if path == "assistant":
        assert code == status
    assert await _messages_stored() == 0
    assert await _booked() == [(5, 5)]
    assert _lines(caplog, ROUTE_LOG) == _failure_line(failure, path)
    # An error's own text is in the log alone: the traceback of these two lines.
    if failure in ("ai-error", "bug"):
        (record,) = [r for r in caplog.records if r.name == ROUTE_LOG]
        assert _TEXT in str(record.exc_info[1])


@BOTH_ROUTES
@pytest.mark.parametrize("failure", _FAILURES)
async def test_a_failed_turn_that_wrote_answers_and_books_what_its_loop_spent(
    turn,  # noqa: F811
    clock,  # noqa: F811
    monkeypatch,
    caplog,
    path,
    failure,
):
    """The turn is kept, and of the four failures only the bug still logs its own line."""
    monkeypatch.setattr(settings, "ai_daily_token_quota", 1000)
    caplog.set_level(logging.INFO, logger=ROUTE_LOG)
    reason = _FAILURES[failure][3]
    loop = _failing(failure, "schedule_config_apply", clock)
    status, body = await turn(path, loop, _Inventory(clock))

    assert (status, body["incomplete"], body["stop_reason"]) == (200, reason, "incomplete")
    assert (body["input_tokens"], body["output_tokens"]) == (5, 5)
    assert [call["name"] for call in body["tool_calls"]] == ["schedule_config_apply"]
    # The reply that ran the call, which the broken loop never handed over.
    assert body["tool_iterations"] == (0 if failure == "bug" else 1)
    assert await _booked() == [(5, 5)]
    own = _failure_line(failure, path) if failure == "bug" else []
    kept = {
        "reservation_id": str(RESERVATION_ID),
        "conversation_id": body["conversation_id"],
        "model": settings.ai_model,
        "input_tokens": 5,
        "output_tokens": 5,
        "stop_reason": "incomplete",
        "question_length": len("rename it"),
        "tool_iterations": body["tool_iterations"],
        "tool_call_count": 1,
        "turn_count": 1,
        "reason": reason,
    }
    assert _lines(caplog, ROUTE_LOG) == [*own, ("ai_assistant_incomplete_after_tools", kept)]


@BOTH_ROUTES
async def test_a_finished_turn_answers_the_loops_result_and_logs_what_it_spent(
    turn,  # noqa: F811
    clock,  # noqa: F811
    monkeypatch,
    caplog,
    path,
):
    """The same facts whichever way the turn was sent (AI-TURN-11, issue #2515)."""
    caplog.set_level(logging.INFO, logger=ROUTE_LOG)
    monkeypatch.setattr(settings, "assistant_per_call_timeout_s", 3.5)
    monkeypatch.setattr(settings, "assistant_tool_result_char_cap", 20)
    provider = _Streaming(
        _reply(ToolUseBlock("toolu_1", "get_device", dict(CALLS["get_device"])), stop="tool_use"),
        _reply("Cut sho", stop="max_tokens", spent=(10, 20)),
    )
    real = _Script()
    real.call, real.call_stream = provider.call, provider.call_stream
    _, body = await turn(path, real, _Inventory(clock))

    assert body["tool_calls"].pop(0)["name"] == "get_device"
    conversation = body.pop("conversation_id")
    assert body == {
        "answer": "Cut sho",
        "model": settings.ai_model,
        "input_tokens": 15,
        "output_tokens": 26,
        "stop_reason": "max_tokens",
        "tool_calls": [],
        "tool_iterations": 2,
        "pending_apply": None,
        "incomplete": None,
    }
    assert [request["timeout_s"] for request in provider.requests] == [3.5, 3.5]
    (result,) = provider.requests[1]["messages"][-1].content
    assert "chars omitted]" in result.content and len(result.content) < 80

    line = {
        "reservation_id": str(RESERVATION_ID),
        "conversation_id": conversation,
        "model": settings.ai_model,
        "input_tokens": 15,
        "output_tokens": 26,
        "stop_reason": "max_tokens",
        "question_length": len("rename it"),
        "tool_iterations": 2,
        "tool_call_count": 1,
        "turn_count": 1,
    }
    assert _lines(caplog, ROUTE_LOG) == [("ai_reservation_assistant", line)]


@BOTH_ROUTES
@pytest.mark.parametrize("end", [None, AIError("later")], ids=["finished", "incomplete"])
async def test_a_stored_turn_is_held_to_the_history_budget_and_its_unreported_tokens_estimated(
    turn,  # noqa: F811
    clock,  # noqa: F811
    monkeypatch,
    path,
    end,
):
    """The budget is applied once, to the conversation with the whole turn in it. The
    provider reports no tokens, so what is booked is a quarter of the length of the
    question and the answer the turn was stored with."""
    monkeypatch.setattr(settings, "ai_daily_token_quota", 100000)
    held: list[int] = []
    real_evict = conversation_repo.evict_to_budget

    async def evict(db, *, conversation):
        held.append(len(await conversation_repo.load_messages(db, conversation_id=conversation.id)))
        return await real_evict(db, conversation=conversation)

    monkeypatch.setattr(conversation_repo, "evict_to_budget", evict)
    write = ToolUseBlock("toolu_1", "schedule_config_apply", dict(CALLS["schedule_config_apply"]))
    provider = _Streaming(
        _reply(write, stop="tool_use", spent=(0, 0)), end or _reply("Scheduled.", spent=(0, 0))
    )
    script = _Script()
    script.call, script.call_stream = provider.call, provider.call_stream
    status, body = await turn(path, script, _Inventory(clock))

    assert status == 200
    assert body["incomplete"] == (None if end is None else "ai_error")
    # The seed with the question, the call, its result, and the answer.
    assert held == [4]
    assert await _booked() == [(0, len("rename it" + body["answer"]) // 4)]


@BOTH_ROUTES
@pytest.mark.parametrize("breaks", ["evict_to_budget", "touch", "commit"])
@pytest.mark.parametrize("end", [None, AIError(_TEXT)], ids=["finished", "incomplete"])
async def test_a_turn_that_cannot_be_saved_is_rolled_back_logged_and_told_as_failed(
    turn,  # noqa: F811
    clock,  # noqa: F811
    monkeypatch,
    caplog,
    path,
    breaks,
    end,
):
    """AI-TURN-11, issue #2514: the same answer on both routes, no row, the tokens booked,
    and the writes no stored turn tells of named in the answer (AI-TURN-13) and on one
    line."""
    monkeypatch.setattr(settings, "ai_daily_token_quota", 1000)
    caplog.set_level(logging.INFO, logger=ROUTE_LOG)
    real_commit, real_touch = AsyncSession.commit, conversation_repo.touch
    saving = []

    async def fail(*_args, **_kwargs):
        raise RuntimeError("database gone")

    async def touch(*args, **kwargs):
        saving.append(True)
        await real_touch(*args, **kwargs)

    async def commit(self):
        if saving.pop() if saving else False:  # not the ones before the loop, nor the booking
            raise RuntimeError("database gone")
        await real_commit(self)

    if breaks == "commit":
        monkeypatch.setattr(conversation_repo, "touch", touch)
        monkeypatch.setattr(AsyncSession, "commit", commit)
    else:
        monkeypatch.setattr(conversation_repo, breaks, fail)
    script = _Script(["schedule_config_apply", "get_device"], end=end)
    code, body = await turn(path, script, _Inventory(clock))
    told = "Assistant call failed\n\nActions that landed before the failure:\n"
    assert (code, body) == (502, {"detail": f"{told}- schedule_config_apply"})
    assert await _messages_stored() == 0
    assert await _booked() == [(5, 5) if end else (10, 10)]

    prefix = "ai_assistant" if path == "assistant" else "ai_assistant_stream"
    lost = {
        "reservation_id": str(RESERVATION_ID),
        "landed_writes": ["schedule_config_apply"],
        "unknown_writes": [],
    }
    loops_own = [(f"{prefix}_failed", {})] if end else []
    assert _lines(caplog, ROUTE_LOG) == [(f"{prefix}_not_saved", lost), *loops_own]


@BOTH_ROUTES
async def test_a_turn_whose_answer_cannot_be_built_is_not_stored(
    turn,  # noqa: F811
    clock,  # noqa: F811
    caplog,
    path,
):
    """The answer is built before the commit, so a value the response model refuses never
    leaves a stored turn that was told as failed."""
    provider = _Streaming(_reply("Done", spent=(5.5, 6)))
    script = _Script()
    script.call, script.call_stream = provider.call, provider.call_stream
    code, body = await turn(path, script, _Inventory(clock))
    assert (code, body) == (502, {"detail": "Assistant call failed"})
    assert await _messages_stored() == 0


@BOTH_ROUTES
async def test_a_turn_that_cannot_be_rolled_back_is_still_told_as_failed(
    turn,  # noqa: F811
    clock,  # noqa: F811
    monkeypatch,
    caplog,
    path,
):
    """And books nothing: the booking's commit would store the question with it."""
    monkeypatch.setattr(settings, "ai_daily_token_quota", 1000)

    async def broken(_self):
        raise RuntimeError("connection gone")

    monkeypatch.setattr(AsyncSession, "rollback", broken)
    code, body = await turn(path, _Script(["get_device"], end=AIError(_TEXT)), _Inventory(clock))
    assert (code, body) == (502, {"detail": "Assistant call failed"})
    assert await _messages_stored() == 0
    assert await _booked() == []
    assert any(r.getMessage().endswith("_rollback_failed") for r in caplog.records)


@BOTH_ROUTES
async def test_a_turn_whose_tools_cannot_be_set_up_is_told_as_failed(
    turn,  # noqa: F811
    clock,  # noqa: F811
    monkeypatch,
    caplog,
    path,
):
    def broken(_self):
        raise OSError("no certificates")

    monkeypatch.setattr(route._Turn, "new_dispatcher", broken)
    code, body = await turn(path, _Script(), _Inventory(clock))
    assert (code, body) == (502, {"detail": "Assistant call failed"})
    assert await _messages_stored() == 0
    prefix = "ai_assistant" if path == "assistant" else "ai_assistant_stream"
    own = {"reservation_id": str(RESERVATION_ID), "error_class": "OSError"}
    assert _lines(caplog, ROUTE_LOG) == [(f"{prefix}_unexpected_error", own)]


# --- The dispatcher's close, after the loop is over ------------------------------------


@BOTH_ROUTES
@pytest.mark.parametrize("close", ["raises", "hangs"])
@pytest.mark.parametrize("tool", ["schedule_config_apply", "get_device"])
@pytest.mark.parametrize("failure", [None, "unreachable"])
async def test_a_client_that_does_not_close_changes_nothing_of_the_turn(
    turn,  # noqa: F811
    clock,  # noqa: F811
    monkeypatch,
    caplog,
    path,
    close,
    tool,
    failure,
):
    """AI-TURN-4, issue #2513: a loop that returned has finished, so its answer is stored
    once and returned; one that failed keeps its own reason."""
    monkeypatch.setattr("app.services.tools.CLIENT_CLOSE_TIMEOUT_SECONDS", 0.02)
    real_aclose = ToolDispatcher.aclose

    async def bad_aclose(self):
        await real_aclose(self)
        if close == "raises":
            raise RuntimeError("close failed")
        # The deadline's scope is closed by now, and takes no new time.
        with contextlib.suppress(RuntimeError):
            clock.run_out()
        await asyncio.Event().wait()

    monkeypatch.setattr(ToolDispatcher, "aclose", bad_aclose)
    script = _Script([tool], end=failure and _FAILURES[failure][0])
    status, body = await turn(path, script, _Inventory(clock))
    (line,) = [r for r in caplog.records if r.getMessage() == "ai_tool_client_close_failed"]
    assert line.error_class == ("RuntimeError" if close == "raises" else "TimeoutError")

    wrote = tool == "schedule_config_apply"
    if failure and not wrote:
        assert body == {"detail": "AI provider is unreachable"}
        assert await _messages_stored() == 0
        return
    answer = INCOMPLETE_AFTER_TOOLS_ANSWER if failure else ANSWER
    reason = "provider_unavailable" if failure else None
    assert (status, body["incomplete"], body["answer"]) == (200, reason, answer)
    stored = await _stored(body["conversation_id"])
    roles = [MessageRole.USER, MessageRole.ASSISTANT, MessageRole.TOOL, MessageRole.ASSISTANT]
    assert [role for role, _ in stored] == roles
    assert stored[-1][1] == [{"type": "text", "text": answer}]


@BOTH_ROUTES
async def test_the_whole_loop_has_one_deadline(turn, clock, monkeypatch, path):  # noqa: F811
    """AI-TURN-4, AI-STREAM-5: no event of the loop buys the next one time."""
    scopes: list[float] = []
    real_timeout = clock.timeout

    def timeout(delay: float):
        scopes.append(delay)
        return real_timeout(delay)

    monkeypatch.setattr(clock, "timeout", timeout)
    await turn(path, _Script(["get_device"], ["get_device"]), _Inventory(clock))
    assert scopes == [settings.assistant_overall_deadline_s]


async def test_the_stream_is_sent_unbuffered_and_uncached(turn, clock):  # noqa: F811
    _use(_Script())
    resp = await _post("assistant/stream", uuid.uuid4(), {"question": "q"})
    assert [event for event, _ in _sse(resp.text)] == ["status", "done"]
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["cache-control"] == "no-cache"
    assert resp.headers["x-accel-buffering"] == "no"
