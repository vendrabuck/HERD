"""An assistant turn that fails, or reaches its deadline, after a write whose outcome is
not known, through both assistant routes (issue #2265, AI-WRITE-7, AI-TURN-6, AI-TURN-10).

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
from app.models.conversation import AssistantConversation, AssistantMessage, MessageRole
from app.routes import reservation_assistant as route
from app.routes.reservation_assistant import (
    ASSISTANT_CALL_FAILED_DETAIL,
    get_reservation_seed_dep,
)
from app.services.ai_client import INCOMPLETE_AFTER_TOOLS_ANSWER, AIProviderUnavailableError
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
from tests.test_tools_peer_answers import CALLS, DEVICE, JOB, MARKER, WRITES, Peers, _read_of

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
DEADLINE = "deadline"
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
    DEADLINE for a call that waits until the deadline passes, or None to answer."""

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
        if self.end is not None:
            raise self.end
        return ProviderResponse([TextBlock(text=ANSWER)], "end_turn", Usage(5, 5), "scripted")

    async def call_stream(self, **kwargs):
        yield StreamDone(response=await self.call(**kwargs))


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
        _use(script)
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
        failed = data["message"] == ASSISTANT_CALL_FAILED_DETAIL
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
    assert body["pending_apply"] is None
    assert peers.writes == [WRITE_OF[tool]]


@BOTH_ROUTES
@BOTH_WRITES
async def test_a_cancelled_write_that_closes_after_its_sibling_is_named(turn, clock, path, tool):
    """The gather ends with the first call that is cancelled, a read here, while the
    write's connection is still closing: the route reads the outcome before the write's
    own code runs again."""
    peers = _Inventory(clock, ports=[HANG], **{WRITE_OF[tool]: [HANG]})
    code, body = await turn(path, _Script(["get_device_ports", tool]), peers)
    assert code == 200, body
    await _assert_kept(turn, path, body, _unknown_text(tool), "timeout")
    assert "ports" in peers.seen and peers.writes == [WRITE_OF[tool]]


@BOTH_ROUTES
@BOTH_WRITES
async def test_the_same_tool_landed_once_and_unknown_once_is_under_each_heading_once(
    turn, clock, path, tool
):
    """The first call of the reply lands and the second waits when the deadline passes.
    Only the one that landed is a job the dialog can open."""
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
    pending = body["pending_apply"]
    assert (pending and pending["job_id"]) == (JOB if tool == SCHEDULE else None)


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
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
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
        await asyncio.wait_for(closed.wait(), 10)
    assert peers.writes == [WRITE_OF[tool]]
