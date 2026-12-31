"""An assistant turn that fails, or reaches its deadline, after a write whose outcome is
not known, through both assistant routes (issue #2265, AI-WRITE-7, AI-TURN-2, AI-TURN-3, AI-TURN-6,
AI-TURN-9, AI-TURN-10, AI-STREAM-4, AI-STREAM-6).

The real loop and the real dispatcher run against a scripted provider (no model is
called) and the peers of test_tools_peer_answers.py; one test puts inventory behind a real
socket. The deadline is the route's own `asyncio.timeout` or `asyncio.timeout_at` scope,
which `_Clock` makes due at the moment the test names, so the cancellation is a real one
and no outcome depends on how fast the host runs.
"""

import asyncio
import json
import uuid

import httpx
import pytest
from app import config as config_module
from app.config import settings
from app.database import Base, engine
from app.main import app
from app.models.ai_usage import AIUsage
from app.models.conversation import AssistantConversation, AssistantMessage, MessageRole
from app.routes import reservation_assistant as route
from app.routes.reservation_assistant import (
    ASSISTANT_CALL_FAILED_DETAIL,
    get_reservation_seed_dep,
)
from app.services.ai_client import (
    INCOMPLETE_AFTER_TOOLS_ANSWER,
    AIProviderUnavailableError,
    AssistantStatus,
    get_ai_client,
)
from app.services.llm_provider import (
    ProviderResponse,
    StreamDone,
    TextBlock,
    ToolUseBlock,
    Usage,
)
from app.services.providers.anthropic_provider import _message_to_anthropic
from app.services.providers.openai_provider import _message_to_openai
from app.services.reservation_context import ReservationSeed
from app.services.tools import ToolDispatcher
from sqlalchemy import func, select

from tests.test_assistant_deep_tool_input_route import (
    RESERVATION_ID,
    _post,
    _Session,
    _sse,
    _stored,
    _use,
)
from tests.test_assistant_loop_ending_tool_call_route import anthropic_unpaired, openai_unpaired
from tests.test_tools_peer_answers import (
    CALLS,
    DEVICE,
    JOB,
    JOB_ROW,
    MARKER,
    WRITES,
    Peers,
    _read_of,
)

ANSWER = "Noted."
CREATE, SCHEDULE = "propose_config_change", "schedule_config_apply"
WRITE_OF = {CREATE: "create", SCHEDULE: "schedule"}
# Written out here, not read from the product: the words the person reads.
UNKNOWN_LINE = {
    CREATE: (
        "- propose_config_change: look under Configuration history on the device's page "
        "before asking for it again"
    ),
    SCHEDULE: (
        "- schedule_config_apply: look under Scheduled applies on the device's page "
        "before asking for it again"
    ),
}
# What the tool panel shows for a call the deadline cut off.
CUT_OFF = "the turn ended before this call finished"
WRITE_CUT_OFF = {
    CREATE: (
        "inventory did not confirm this propose_config_change call (the turn ended before it "
        "answered), so it is not known whether the configuration version was stored. Do not "
        "repeat the call: tell the user to look under Configuration history on the device's "
        "page first"
    ),
    SCHEDULE: (
        "inventory did not confirm this schedule_config_apply call (the turn ended before it "
        "answered), so it is not known whether the dry run was scheduled. Do not repeat the "
        "call: tell the user to look under Scheduled applies on the device's page first"
    ),
}
DEADLINE = "deadline"
SILENT = "silent"
HANG = "hang"


def _unknown_text(*tools: str) -> str:
    return "\n".join(
        [
            INCOMPLETE_AFTER_TOOLS_ANSWER,
            "",
            "Actions whose outcome is not known:",
            *(UNKNOWN_LINE[tool] for tool in tools),
        ]
    )


def _calls(body: dict) -> list[tuple[str, str | None]]:
    return [(call["name"], call["error"]) for call in body["tool_calls"]]


class _Clock:
    """The route's `asyncio`, whose deadline scope a test makes due."""

    def __init__(self) -> None:
        self.scope: asyncio.Timeout | None = None

    def __getattr__(self, name: str):
        return getattr(asyncio, name)

    def timeout(self, delay: float) -> asyncio.Timeout:
        self.scope = asyncio.timeout(delay)
        return self.scope

    def timeout_at(self, when: float) -> asyncio.Timeout:
        self.scope = asyncio.timeout_at(when)
        return self.scope

    def run_out(self) -> None:
        self.scope.reschedule(asyncio.get_running_loop().time())


class _Inventory(Peers):
    """Every peer, usable but for the reads a test plans: `plan` holds the answers of one
    read in order, and HANG is one that never comes. The deadline passes once `hangs`
    requests wait. A write's connection takes a while to close when it is cancelled, as a
    real one's does."""

    def __init__(self, clock: _Clock, **plan) -> None:
        super().__init__()
        self.clock = clock
        self.plan = {read: list(answers) for read, answers in plan.items()}
        self.hangs = sum(answers.count(HANG) for answers in self.plan.values())

    def __call__(self, request: httpx.Request):
        read = _read_of(request)
        planned = self.plan.get(read)
        answer = self.bad[read] = planned.pop(0) if planned else None
        if read == "reservation":
            self.bad[read] = json.dumps(
                {"id": str(RESERVATION_ID), "device_ids": [DEVICE]}
            ).encode()
        if answer != HANG:
            return super().__call__(request)
        self.seen.append(read)
        return self._hang(read)

    async def _hang(self, read: str) -> httpx.Response:
        self.hangs -= 1
        if self.hangs == 0:
            self.clock.run_out()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            for _ in range(200 if read in WRITES else 0):
                await asyncio.sleep(0)
            raise


class _Script:
    """Answers each of `steps`, the tools of one reply, then `end`: an exception to raise,
    DEADLINE for a call that waits until the deadline passes, SILENT for a reply that holds
    nothing, or None to answer."""

    def __init__(self, *steps: list[str], end=None, clock: _Clock | None = None) -> None:
        self.steps = steps
        self.end = end
        self.clock = clock
        self.calls: list[list] = []

    async def call(self, *, messages, **_kwargs) -> ProviderResponse:
        step = len(self.calls)
        self.calls.append(list(messages))
        if step < len(self.steps):
            uses = [
                ToolUseBlock(id=f"toolu_{step}_{i}", name=name, input=dict(CALLS[name]))
                for i, name in enumerate(self.steps[step])
            ]
            return ProviderResponse(uses, "tool_use", Usage(5, 5), "scripted")
        if self.end == DEADLINE:
            self.clock.run_out()
            await asyncio.Event().wait()
        if self.end == SILENT:
            return ProviderResponse([], "end_turn", Usage(5, 5), "scripted")
        if self.end is not None:
            raise self.end
        return ProviderResponse([TextBlock(text=ANSWER)], "end_turn", Usage(5, 5), "scripted")

    async def call_stream(self, **kwargs):
        yield StreamDone(response=await self.call(**kwargs))


class _NoResult:
    """The streamed loop, ending with no result after one call of `tool`."""

    def __init__(self, tool: str) -> None:
        self.tool = tool

    async def answer_reservation_question_streaming(self, *, dispatcher, usage, **_kwargs):
        usage.input_tokens += 5
        yield AssistantStatus(message="running tools", tools=[self.tool])
        await dispatcher.dispatch(self.tool, dict(CALLS[self.tool]))


@pytest.fixture(autouse=True)
async def _tables():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    app.dependency_overrides.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    monkeypatch.setattr(config_module.settings, "ai_api_key", "sk-ant-fake")
    monkeypatch.setattr(settings, "ai_write_tools_enabled", True)

    async def gather() -> ReservationSeed:
        return ReservationSeed(reservation={"id": str(RESERVATION_ID)})

    app.dependency_overrides[get_reservation_seed_dep] = lambda: gather
    clock = _Clock()
    monkeypatch.setattr(route, "asyncio", clock)
    return clock


USER = uuid.uuid4()


@pytest.fixture
def turn(monkeypatch, clock):
    """Run one turn on a route; answers the response as (status, body), a streamed
    turn's `error` frame as the status the buffered route has for it."""
    real_init = ToolDispatcher.__init__

    async def run(path: str, script: _Script, peers=None, conversation_id=None):
        def init(self, **kwargs):
            client = httpx.AsyncClient(transport=httpx.MockTransport(peers))
            real_init(self, **{**kwargs, "http_client": client})
            self._owned_client = True

        if peers is not None:
            monkeypatch.setattr(ToolDispatcher, "__init__", init)
        if isinstance(script, _Script):
            _use(script)
        else:
            app.dependency_overrides[get_ai_client] = lambda: script
        question = {"question": "rename it"}
        if conversation_id is not None:
            question["conversation_id"] = conversation_id
        resp = await _post(path, USER, question)
        assert MARKER not in resp.text
        if path == "assistant":
            return resp.status_code, resp.json()
        assert resp.status_code == 200, resp.text
        frames = _sse(resp.text)
        assert [event for event, _ in frames[:-1] if event in ("done", "error")] == []
        event, data = frames[-1]
        if event == "done":
            return 200, data
        assert event == "error"
        failed = data["message"].startswith(ASSISTANT_CALL_FAILED_DETAIL)
        return 502 if failed else 504, {"detail": data["message"]}

    return run


async def _rows(model) -> int:
    async with _Session() as db:
        return await db.scalar(select(func.count()).select_from(model))


async def _assert_kept(turn, path: str, body: dict, text: str, reason: str) -> list:
    """The turn is kept with `text`, the same in the answer and in the stored closing
    message, and the next turn replays it. Answers the stored messages."""
    assert (body["stop_reason"], body["incomplete"]) == ("incomplete", reason)
    assert body["answer"] == text
    stored = await _stored(body["conversation_id"])
    assert stored[-1] == (MessageRole.ASSISTANT, [{"type": "text", "text": text}])

    after = _Script()
    status, answered = await turn(path, after, conversation_id=body["conversation_id"])
    assert (status, answered["answer"]) == (200, ANSWER)
    assert answered["incomplete"] is None
    (resent,) = after.calls
    assert len(resent) == len(stored) + 1
    assert [m.role for m in resent] == ["user", "assistant"] * (len(resent) // 2) + ["user"]
    assert resent[-2].content == [TextBlock(text=text)]
    assert anthropic_unpaired([_message_to_anthropic(m) for m in resent]) == []
    assert openai_unpaired([w for m in resent for w in _message_to_openai(m)]) == []
    return stored


BOTH_ROUTES = pytest.mark.parametrize("path", ["assistant", "assistant/stream"])
BOTH_WRITES = pytest.mark.parametrize("tool", [CREATE, SCHEDULE])
ENDS = pytest.mark.parametrize(
    "end,reason,status",
    [
        (RuntimeError("later"), "ai_error", 502),
        (DEADLINE, "timeout", 504),
    ],
    ids=["provider-fails", "deadline"],
)


@BOTH_ROUTES
@BOTH_WRITES
@ENDS
@pytest.mark.parametrize("answer", [httpx.ReadTimeout, httpx.RemoteProtocolError, 500])
async def test_a_turn_that_fails_after_a_write_nobody_confirmed_is_kept(
    turn, clock, path, tool, end, reason, status, answer
):
    if answer == 500:
        answer = httpx.Response(500, text=MARKER)
    peers = _Inventory(clock, **{WRITE_OF[tool]: [answer]})
    code, body = await turn(path, _Script([tool], end=end, clock=clock), peers)

    assert code == 200, body
    stored = await _assert_kept(turn, path, body, _unknown_text(tool), reason)
    # The tool's own iteration is stored too, with what it told the model.
    assert [role for role, _ in stored] == [
        MessageRole.USER,
        MessageRole.ASSISTANT,
        MessageRole.TOOL,
        MessageRole.ASSISTANT,
    ]
    (call,) = body["tool_calls"]
    assert call["name"] == tool
    assert "it is not known whether" in call["error"]
    assert body["pending_apply"] is None
    assert peers.writes == [WRITE_OF[tool]]


@BOTH_ROUTES
async def test_an_unreachable_provider_after_a_write_nobody_confirmed_keeps_the_turn(
    turn, clock, path
):
    peers = _Inventory(clock, create=[httpx.ReadError])
    script = _Script([CREATE], end=AIProviderUnavailableError("down"))
    code, body = await turn(path, script, peers)
    assert code == 200, body
    await _assert_kept(turn, path, body, _unknown_text(CREATE), "provider_unavailable")


@BOTH_ROUTES
@BOTH_WRITES
async def test_a_write_the_deadline_cancels_in_flight_is_named(turn, clock, path, tool):
    peers = _Inventory(clock, **{WRITE_OF[tool]: [HANG]})
    code, body = await turn(path, _Script([tool]), peers)

    assert code == 200, body
    stored = await _assert_kept(turn, path, body, _unknown_text(tool), "timeout")
    # The cancelled iteration is not stored: nothing but the closing text tells of it.
    assert [role for role, _ in stored] == [MessageRole.USER, MessageRole.ASSISTANT]
    assert _calls(body) == [(tool, WRITE_CUT_OFF[tool])]
    assert body["pending_apply"] is None
    assert peers.writes == [WRITE_OF[tool]]


@BOTH_ROUTES
@BOTH_WRITES
async def test_a_cancelled_write_that_closes_after_its_sibling_is_named(turn, clock, path, tool):
    """The gather ends with the first call that is cancelled, a read here, while the
    write's connection is still closing: the route reads the outcome, and lists the call,
    before the write's own code runs again."""
    peers = _Inventory(clock, ports=[HANG], **{WRITE_OF[tool]: [HANG]})
    code, body = await turn(path, _Script(["get_device_ports", tool]), peers)
    assert code == 200, body
    await _assert_kept(turn, path, body, _unknown_text(tool), "timeout")
    assert _calls(body) == [("get_device_ports", CUT_OFF), (tool, WRITE_CUT_OFF[tool])]
    assert "ports" in peers.seen and peers.writes == [WRITE_OF[tool]]


@BOTH_ROUTES
@BOTH_WRITES
async def test_the_same_tool_landed_once_and_unknown_once_is_under_each_heading_once(
    turn, clock, path, tool
):
    """The first call of the reply lands and the second waits when the deadline passes. The
    job that landed is not the last one asked for, so no dialog opens for it."""
    peers = _Inventory(clock, **{WRITE_OF[tool]: [None, HANG]})
    code, body = await turn(path, _Script([tool, tool]), peers)
    assert code == 200, body
    text = "\n".join(
        [
            INCOMPLETE_AFTER_TOOLS_ANSWER,
            "",
            "Actions that landed before the failure:",
            f"- {tool}",
            "",
            "Actions whose outcome is not known:",
            UNKNOWN_LINE[tool],
        ]
    )
    await _assert_kept(turn, path, body, text, "timeout")
    assert _calls(body) == [(tool, None), (tool, WRITE_CUT_OFF[tool])]
    assert body["pending_apply"] is None


@BOTH_ROUTES
@BOTH_WRITES
async def test_two_cancelled_writes_of_one_tool_are_two_lines(turn, clock, path, tool):
    peers = _Inventory(clock, **{WRITE_OF[tool]: [HANG, HANG]})
    code, body = await turn(path, _Script([tool, tool]), peers)
    assert code == 200, body
    await _assert_kept(turn, path, body, _unknown_text(tool, tool), "timeout")
    assert _calls(body) == [(tool, WRITE_CUT_OFF[tool])] * 2


@BOTH_ROUTES
@pytest.mark.parametrize("tools", [[CREATE, SCHEDULE], [SCHEDULE, CREATE]])
async def test_two_unknown_writes_are_listed_in_the_order_they_were_asked_for(
    turn, clock, path, tools
):
    peers = _Inventory(clock, create=[HANG], schedule=[HANG])
    code, body = await turn(path, _Script(tools), peers)
    assert code == 200, body
    await _assert_kept(turn, path, body, _unknown_text(*tools), "timeout")


@BOTH_ROUTES
@pytest.mark.parametrize("end", [RuntimeError("later"), None], ids=["fails", "finishes"])
@pytest.mark.parametrize(
    "answers,job",
    [
        ([None, httpx.ReadTimeout], None),
        ([httpx.ReadTimeout, None], JOB),
        ([None, httpx.ConnectError], JOB),
        ([None, httpx.ReadTimeout, httpx.ConnectError], None),
    ],
    ids=["landed-then-unknown", "unknown-then-landed", "landed-then-not-sent", "all-three"],
)
async def test_the_dialog_opens_for_the_last_job_or_not_at_all(
    turn, clock, path, end, answers, job
):
    """AI-TURN-3: a job that landed does not stand in for a later one that may exist; an
    earlier one that may exist, or a later one that does not, takes nothing from it. The
    rule holds for a turn that finishes too."""
    peers = _Inventory(clock, schedule=answers)
    code, body = await turn(path, _Script(*[[SCHEDULE]] * len(answers), end=end), peers)
    assert code == 200, body
    assert body["incomplete"] == (None if end is None else "ai_error")
    pending = body["pending_apply"]
    assert (pending and pending["job_id"]) == job


@BOTH_ROUTES
@pytest.mark.parametrize(
    "answers,after,job",
    [([None], CREATE, JOB), ([None, httpx.ReadTimeout], "get_device", None)],
    ids=["an-unknown-version", "a-read"],
)
async def test_a_later_call_of_another_tool_changes_nothing_for_the_dialog(
    turn, clock, path, answers, after, job
):
    """AI-TURN-3 is about the schedule calls: a later version of unknown outcome does not
    close the dialog, and a later read that worked does not open it."""
    peers = _Inventory(clock, schedule=answers, create=[httpx.ReadTimeout])
    code, body = await turn(path, _Script(*[[SCHEDULE]] * len(answers), [after]), peers)
    assert code == 200, body
    pending = body["pending_apply"]
    assert (pending and pending["job_id"]) == job


@BOTH_ROUTES
async def test_a_later_job_that_lands_beside_a_cancelled_one_opens_the_dialog(turn, clock, path):
    """Two calls of one reply: the order is the one they were asked in."""
    peers = _Inventory(clock, schedule=[HANG, None])
    code, body = await turn(path, _Script([SCHEDULE, SCHEDULE]), peers)
    assert code == 200, body
    assert _calls(body) == [(SCHEDULE, WRITE_CUT_OFF[SCHEDULE]), (SCHEDULE, None)]
    assert body["pending_apply"]["job_id"] == JOB


@BOTH_ROUTES
@pytest.mark.parametrize("order", [[0, 1], [1, 0]], ids=["in-order", "the-first-last"])
@pytest.mark.parametrize("end", [RuntimeError("later"), None], ids=["fails", "finishes"])
@pytest.mark.parametrize("last_read", [True, False], ids=["read", "id-not-read"])
async def test_of_two_jobs_of_one_reply_the_dialog_is_for_the_one_asked_for_last(
    turn, clock, path, order, end, last_read
):
    """AI-TURN-3, issue #2470: whichever inventory answers last. An answer without the
    last job's id opens none."""
    jobs = [str(uuid.uuid4()), str(uuid.uuid4())]
    answered = [asyncio.Event(), asyncio.Event()]
    peers = _Inventory(clock)

    async def schedule(n: int) -> httpx.Response:
        if order.index(n) == 1:
            await answered[order[0]].wait()
        answered[n].set()
        body = {**JOB_ROW, "id": jobs[n]}
        if n == 1 and not last_read:
            del body["id"]
        return httpx.Response(201, json=body)

    def handler(request: httpx.Request):
        if _read_of(request) != "schedule":
            return peers(request)
        peers.seen.append("schedule")
        return schedule(peers.seen.count("schedule") - 1)

    code, body = await turn(path, _Script([SCHEDULE, SCHEDULE], end=end), handler)
    assert code == 200, body
    pending = body["pending_apply"]
    assert (pending and pending["job_id"]) == (jobs[1] if last_read else None)


@BOTH_ROUTES
@BOTH_WRITES
@pytest.mark.parametrize("status", [422, 403])
async def test_a_write_that_lands_after_a_refused_one_is_named_when_its_iteration_is_cut(
    turn, clock, path, tool, status
):
    """AI-TURN-7, issue #2469: a refusal the tool hands the model as a result, not as an
    error (a 422 of propose_config_change), is no landed write either."""
    refusal = httpx.Response(status, json={"detail": "no"})
    peers = _Inventory(clock, ports=[HANG], **{WRITE_OF[tool]: [refusal, None]})
    code, body = await turn(path, _Script([tool], [tool, "get_device_ports"]), peers)
    assert code == 200, body
    text = f"{INCOMPLETE_AFTER_TOOLS_ANSWER}\n\nActions that landed before the failure:\n- {tool}"
    await _assert_kept(turn, path, body, text, "timeout")
    assert peers.writes == [WRITE_OF[tool]] * 2


@BOTH_ROUTES
@pytest.mark.parametrize(
    "tools,answers,named",
    [
        ([CREATE], [httpx.ReadTimeout], [CREATE]),
        ([SCHEDULE], [httpx.ReadTimeout], [SCHEDULE]),
        ([CREATE, "get_device", SCHEDULE], [500, 500], [CREATE, SCHEDULE]),
        ([CREATE, CREATE], [None, httpx.ReadTimeout], [CREATE]),
        ([CREATE], [None], []),
        ([SCHEDULE], [403], []),
        (["get_device"], [], []),
    ],
    ids=["version", "dry-run", "both", "one-of-two", "landed", "refused", "a-read"],
)
async def test_a_turn_that_ends_without_a_word_names_its_writes_of_unknown_outcome(
    turn, clock, path, tools, answers, named
):
    """AI-LOOP-5, issue #2468: it does not invite the person to ask again for a write that
    may be done. With no such write the sentence is the one it was."""
    answers = [
        httpx.Response(a, json={"detail": "no"}) if isinstance(a, int) else a for a in answers
    ]
    plan: dict[str, list] = {}
    for tool in (t for t in tools if t in WRITE_OF):
        plan.setdefault(WRITE_OF[tool], []).append(answers.pop(0))
    code, body = await turn(path, _Script(tools, end=SILENT), _Inventory(clock, **plan))
    sentence = "I ran the steps above but did not produce a summary. Check the tool results for "
    text = f"{sentence}what was done, or ask me again."
    if named:
        lines = ["Actions whose outcome is not known:", *(UNKNOWN_LINE[tool] for tool in named)]
        text = "\n".join([f"{sentence}what was done.", "", *lines])
    assert (code, body["answer"], body["incomplete"]) == (200, text, None)
    stored = await _stored(body["conversation_id"])
    assert stored[-1] == (MessageRole.ASSISTANT, [{"type": "text", "text": text}])


@BOTH_ROUTES
async def test_an_unnamed_exception_after_a_write_nobody_confirmed_keeps_the_turn(
    turn, clock, monkeypatch, caplog, path
):
    """AI-TURN-9, AI-STREAM-6: an exception of the loop's own, not the provider's, which
    the client would turn into an AIError."""
    real_dispatch = ToolDispatcher.dispatch

    async def dispatch(self, tool_name, tool_input):
        if tool_name == "get_device":
            raise ZeroDivisionError(MARKER)
        return await real_dispatch(self, tool_name, tool_input)

    monkeypatch.setattr(ToolDispatcher, "dispatch", dispatch)
    peers = _Inventory(clock, create=[httpx.ReadTimeout])
    code, body = await turn(path, _Script([CREATE], ["get_device"]), peers)
    assert code == 200, body
    (record,) = [r for r in caplog.records if r.levelname == "ERROR"]
    assert record.exc_info[0] is ZeroDivisionError
    await _assert_kept(turn, path, body, _unknown_text(CREATE), "ai_error")


@BOTH_WRITES
@pytest.mark.parametrize("answer", [None, httpx.ReadTimeout, httpx.ConnectError])
async def test_a_stream_with_no_result_keeps_a_turn_whose_write_may_have_landed(
    turn, clock, monkeypatch, caplog, tool, answer
):
    """AI-STREAM-4: the loop always yields a result or raises, so a stand-in ends here. The
    quota is on: recording a failed turn's tokens commits, and would store the question if
    the turn were not rolled back first."""
    monkeypatch.setattr(settings, "ai_daily_token_quota", 1_000_000)
    path = "assistant/stream"
    peers = _Inventory(clock, **{WRITE_OF[tool]: [answer]})
    code, body = await turn(path, _NoResult(tool), peers)
    assert peers.writes == [WRITE_OF[tool]]
    if answer is httpx.ConnectError:
        assert body == {"detail": "Assistant produced no answer"}
        assert await _rows(AssistantConversation) == await _rows(AssistantMessage) == 0
        assert await _rows(AIUsage) == 1
        (record,) = [r for r in caplog.records if r.levelname == "ERROR"]
        assert record.getMessage() == "ai_assistant_stream_failed"
        return
    landed = f"{INCOMPLETE_AFTER_TOOLS_ANSWER}\n\nActions that landed before the failure:\n- {tool}"
    assert code == 200, body
    text = landed if answer is None else _unknown_text(tool)
    await _assert_kept(turn, path, body, text, "ai_error")


@BOTH_ROUTES
@pytest.mark.parametrize(
    "steps,end,answer,messages",
    [
        ([], None, ANSWER, 2),
        ([[CREATE]], RuntimeError("later"), _unknown_text(CREATE), 4),
    ],
    ids=["finished", "kept-as-incomplete"],
)
async def test_a_stored_turn_whose_tokens_cannot_be_booked_is_answered_as_stored(
    turn, clock, monkeypatch, caplog, path, steps, end, answer, messages
):
    """AI-TURN-8, AI-QUOTA-9: once a turn is committed, its answer says what was
    committed, whatever becomes of the accounting, and the conversation goes on."""
    monkeypatch.setattr(settings, "ai_daily_token_quota", 1_000_000)

    async def broken(*_args, **_kwargs):
        raise RuntimeError(MARKER)

    monkeypatch.setattr(route.usage_repo, "add_tokens", broken)
    peers = _Inventory(clock, create=[httpx.ReadTimeout])
    code, body = await turn(path, _Script(*steps, end=end), peers)
    assert (code, body["answer"]) == (200, answer)
    assert await _rows(AssistantMessage) == messages
    (line,) = [r for r in caplog.records if r.getMessage() == "ai_usage_not_recorded"]
    assert (line.input_tokens, line.output_tokens) == (5, 5)

    code, after = await turn(path, _Script(), conversation_id=body["conversation_id"])
    assert (code, after["answer"]) == (200, ANSWER)
    assert await _rows(AssistantMessage) == messages + 2


@BOTH_ROUTES
@BOTH_WRITES
@ENDS
@pytest.mark.parametrize("answer", [httpx.ConnectError, 503, 422])
async def test_a_turn_that_fails_after_a_write_that_did_not_land_is_rolled_back(
    turn, clock, path, tool, end, reason, status, answer
):
    if isinstance(answer, int):
        answer = httpx.Response(answer, json={"detail": "no"})
    peers = _Inventory(clock, **{WRITE_OF[tool]: [answer]})
    code, body = await turn(path, _Script([tool], end=end, clock=clock), peers)
    assert code == status, body
    assert await _rows(AssistantConversation) == await _rows(AssistantMessage) == 0
    assert peers.writes == [WRITE_OF[tool]]


@BOTH_ROUTES
async def test_a_deadline_before_the_write_is_sent_rolls_back(turn, clock, path):
    """The write tool is cancelled while it reads the template: no write was sent."""
    peers = _Inventory(clock, template=[HANG])
    code, body = await turn(path, _Script([CREATE]), peers)
    assert code == 504, body
    assert await _rows(AssistantConversation) == await _rows(AssistantMessage) == 0
    assert peers.writes == []


@BOTH_ROUTES
@BOTH_WRITES
async def test_a_write_cancelled_on_a_real_connection_is_named(
    turn, clock, monkeypatch, path, tool
):
    """The real client on a real socket: the server takes the whole request and never
    answers it, and the deadline then cancels the read of the answer."""
    # The dispatcher's own client reads the environment: no proxy may stand in between.
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    peers = _Inventory(clock)
    closed = asyncio.Event()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while head := await reader.readline():
                method, target, _ = head.decode().split(" ", 2)
                length = 0
                while (line := await reader.readline()) != b"\r\n":
                    name, value = line.decode().split(":", 1)
                    if name.lower() == "content-length":
                        length = int(value)
                await reader.readexactly(length)
                request = httpx.Request(method, f"http://peer{target}")
                if _read_of(request) in WRITES:
                    peers.seen.append(_read_of(request))
                    clock.run_out()
                    assert await reader.read() == b""
                    closed.set()
                    return
                content = peers(request).content
                writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: %d\r\n\r\n" % len(content))
                writer.write(content)
                await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    monkeypatch.setattr(settings, "inventory_service_url", url)
    monkeypatch.setattr(settings, "reservations_service_url", url)
    async with server:
        code, body = await turn(path, _Script([tool]))
        assert code == 200, body
        await _assert_kept(turn, path, body, _unknown_text(tool), "timeout")
        assert _calls(body) == [(tool, WRITE_CUT_OFF[tool])]
        await asyncio.wait_for(closed.wait(), 10)
    assert peers.writes == [WRITE_OF[tool]]
