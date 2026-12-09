"""Issue #1929, functional: a reply that ends the tool loop while holding tool calls.

POST /reservations/{id}/assistant and its streaming twin run the real AIClient loop
and the real provider classes, AnthropicProvider and OpenAICompatProvider, whose SDK
client is replaced by a scripted stand-in that records each request exactly as the
provider hands it to the SDK (the wire format) and, like both real APIs, refuses a
request whose history holds a tool call without its result or a result without its
call. The real ToolDispatcher runs on a mock transport standing in for inventory.

Every loop exit that can store a reply holding tool calls is driven: a reply that
ends the loop with stop reason `end_turn`, `max_tokens`, or another non-tool reason
(OpenAI's `stop`, `length`, `content_filter`), and the forced closing reply after
the iteration cap, with a non-tool stop reason and with `tool_use` (the closing call
refuses tool use, AI-LOOP-3, but a model may still answer with calls). Each turn
first dispatches one call, so the stored history holds a paired call the fix must
keep; then the loop-ending reply carries text and two calls. A second turn must
replay: each call in the resent history answered by its result, in the provider's
own wire format. A conversation stored before the fix, with an unanswered call
already in a row, must replay too.

Every request either provider sends here, the closing call included, also defines
every tool its history names (`undefined_tools`), and the closing call carries the
tool choice of none in its wire format.
"""

import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import jwt
import pytest
from app import config as config_module
from app.config import settings
from app.database import Base, engine
from app.main import app
from app.models.conversation import AssistantConversation, AssistantMessage, MessageRole
from app.routes.reservation_assistant import get_reservation_seed_dep
from app.services.ai_client import AIClient, get_ai_client
from app.services.conversation_repo import _blocks_to_json
from app.services.llm_provider import TextBlock, ToolResultBlock, ToolUseBlock
from app.services.providers.anthropic_provider import AnthropicProvider
from app.services.providers.openai_provider import OpenAICompatProvider
from app.services.reservation_context import ReservationSeed
from app.services.tools import ToolDispatcher
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

RESERVATION_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
DEVICE = uuid.UUID("33333333-3333-3333-3333-333333333333")
ANSWER = "r1 is up; I would also check its ports."
NEXT_ANSWER = "Noted."
UNPAIRED = "history holds a tool call without its result, or a result without its call"

_Session = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    monkeypatch.setattr(config_module.settings, "ai_api_key", "sk-ant-fake")
    yield
    app.dependency_overrides.clear()


@pytest.fixture
def harness(monkeypatch):
    """The real dispatcher with get_device answered by a mock inventory."""
    seen: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        if request.method == "GET" and request.url.path.endswith(f"/{RESERVATION_ID}"):
            return httpx.Response(
                200, json={"id": str(RESERVATION_ID), "device_ids": [str(DEVICE)]}
            )
        if request.method == "GET" and request.url.path.endswith(f"/devices/{DEVICE}"):
            return httpx.Response(200, json={"id": str(DEVICE), "name": "r1"})
        return httpx.Response(404)

    real_init = ToolDispatcher.__init__

    def init_with_mock_upstream(self, **kwargs):
        kwargs["http_client"] = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        real_init(self, **kwargs)
        self._owned_client = True

    monkeypatch.setattr(ToolDispatcher, "__init__", init_with_mock_upstream)

    async def gather() -> ReservationSeed:
        return ReservationSeed(
            reservation={"id": str(RESERVATION_ID), "status": "ACTIVE"},
            devices=[{"id": str(DEVICE), "name": "r1", "status": "RESERVED"}],
        )

    app.dependency_overrides[get_reservation_seed_dep] = lambda: gather
    return seen


def _token(sub: uuid.UUID) -> str:
    payload = {
        "sub": str(sub),
        "role": "user",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
    }
    return jwt.encode(
        payload, config_module.settings.secret_key, algorithm=config_module.settings.algorithm
    )


# --- The pairing rule of each wire format ----------------------------------------


def anthropic_unpaired(messages: list[dict]) -> list[str]:
    """What breaks the Anthropic Messages rule: every tool_use is answered by a
    tool_result in the very next message, and every tool_result answers a tool_use of
    the message right before it."""
    problems = []
    for index, message in enumerate(messages):
        blocks = message["content"] if isinstance(message["content"], list) else []
        calls = {b["id"] for b in blocks if b["type"] == "tool_use"}
        results = {b["tool_use_id"] for b in blocks if b["type"] == "tool_result"}
        if calls:
            following = messages[index + 1] if index + 1 < len(messages) else None
            answered = (
                {b["tool_use_id"] for b in following["content"] if b["type"] == "tool_result"}
                if following is not None and following["role"] == "user"
                else set()
            )
            problems += [f"call {i} unanswered" for i in sorted(calls - answered)]
        if results:
            before = messages[index - 1] if index > 0 else None
            asked = (
                {b["id"] for b in before["content"] if b["type"] == "tool_use"}
                if before is not None and before["role"] == "assistant"
                else set()
            )
            problems += [f"result {i} has no call" for i in sorted(results - asked)]
    return problems


def openai_unpaired(messages: list[dict]) -> list[str]:
    """What breaks the OpenAI chat rule: an assistant message's tool_calls are each
    answered by a `tool` message among the ones right after it, and every `tool`
    message answers a call of the assistant message those tool messages follow."""
    problems = []
    open_calls: set[str] = set()
    for message in messages:
        if message["role"] == "tool":
            if message["tool_call_id"] not in open_calls:
                problems.append(f"result {message['tool_call_id']} has no call")
            open_calls.discard(message["tool_call_id"])
            continue
        problems += [f"call {i} unanswered" for i in sorted(open_calls)]
        open_calls = {c["id"] for c in message.get("tool_calls") or []}
    problems += [f"call {i} unanswered" for i in sorted(open_calls)]
    return problems


def undefined_tools(wire_name: str, request: dict) -> list[str]:
    """The names of the tools the request's history calls that its `tools` field does
    not define, in either wire format; empty for a request that defines them all."""
    if wire_name == "anthropic":
        used = {
            b["name"]
            for m in request["messages"]
            if isinstance(m["content"], list)
            for b in m["content"]
            if b["type"] == "tool_use"
        }
        defined = {t["name"] for t in request.get("tools") or []}
    else:
        used = {
            c["function"]["name"] for m in request["messages"] for c in m.get("tool_calls") or []
        }
        defined = {t["function"]["name"] for t in request.get("tools") or []}
    return sorted(used - defined)


# The tool choice of none in each wire format.
NONE_CHOICE = {"anthropic": {"type": "none"}, "openai": "none"}


# --- The scripted SDKs ------------------------------------------------------------

# A neutral stop reason as each API spells it.
ANTHROPIC_STOP = {
    "tool_use": "tool_use",
    "end_turn": "end_turn",
    "max_tokens": "max_tokens",
    "other": "refusal",
}
OPENAI_STOP = {
    "tool_use": "tool_calls",
    "end_turn": "stop",
    "max_tokens": "length",
    "other": "content_filter",
}


class _Wire:
    """The scripted SDK of one provider: answers each request with the next reply of
    `script` (text, [(call id, tool name, input)], neutral stop reason), records the
    request's messages as the provider built them, and refuses an unpaired one."""

    def __init__(self, script: list[tuple[str | None, list[tuple], str]]) -> None:
        self.script = list(script)
        self.requests: list[dict] = []

    def take(self, kwargs: dict, check) -> tuple[str | None, list[tuple], str]:
        self.requests.append(kwargs)
        problems = check(kwargs["messages"])
        if problems:
            raise ValueError(f"{UNPAIRED}: {problems}")
        return self.script.pop(0)


class _AnthropicWire(_Wire):
    def provider(self) -> AnthropicProvider:
        built = AnthropicProvider(api_key="sk-ant-fake", model="m")
        built._client = SimpleNamespace(
            messages=SimpleNamespace(create=self._create, stream=self._stream)
        )
        return built

    def _message(self, kwargs: dict) -> SimpleNamespace:
        text, calls, stop = self.take(kwargs, anthropic_unpaired)
        content = [SimpleNamespace(type="text", text=text)] if text else []
        content += [
            SimpleNamespace(type="tool_use", id=i, name=n, input=args) for i, n, args in calls
        ]
        return SimpleNamespace(
            content=content,
            usage=SimpleNamespace(input_tokens=5, output_tokens=5),
            stop_reason=ANTHROPIC_STOP[stop],
        )

    async def _create(self, **kwargs):
        return self._message(kwargs)

    def _stream(self, **kwargs):
        message = self._message(kwargs)

        class _Stream:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def __aiter__(self):
                for block in message.content:
                    if block.type == "text":
                        yield SimpleNamespace(type="text", text=block.text)

            async def get_final_message(self):
                return message

        return _Stream()


class _OpenAIWire(_Wire):
    def provider(self) -> OpenAICompatProvider:
        built = OpenAICompatProvider(api_key="sk-test", base_url=None, model="m")
        built._client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=self._create))
        )
        return built

    async def _create(self, **kwargs):
        text, calls, stop = self.take(kwargs, openai_unpaired)
        tool_calls = [
            SimpleNamespace(
                id=i, type="function", function=SimpleNamespace(name=n, arguments=json.dumps(a))
            )
            for i, n, a in calls
        ]
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=text, tool_calls=tool_calls or None),
                    finish_reason=OPENAI_STOP[stop],
                )
            ],
            usage=SimpleNamespace(prompt_tokens=5, completion_tokens=5),
        )


WIRES = {"anthropic": _AnthropicWire, "openai": _OpenAIWire}


def test_the_checkers_hold_each_rule():
    """The two checkers refuse an unanswered call and an unasked result and pass a
    paired history, so a passing test below never passes on a blind checker."""
    call = {"type": "tool_use", "id": "a", "name": "get_device", "input": {}}
    result = {"type": "tool_result", "tool_use_id": "a", "content": "{}", "is_error": False}
    text = {"type": "text", "text": "x"}
    assert (
        anthropic_unpaired(
            [
                {"role": "user", "content": [text]},
                {"role": "assistant", "content": [call]},
                {"role": "user", "content": [result]},
                {"role": "assistant", "content": [text]},
            ]
        )
        == []
    )
    assert anthropic_unpaired(
        [{"role": "assistant", "content": [text, call]}, {"role": "user", "content": [text]}]
    ) == ["call a unanswered"]
    assert anthropic_unpaired(
        [{"role": "assistant", "content": [text]}, {"role": "user", "content": [result]}]
    ) == ["result a has no call"]
    # A result two messages later answers nothing: the call stays open and the result
    # has no call right before it.
    assert anthropic_unpaired(
        [
            {"role": "assistant", "content": [call]},
            {"role": "user", "content": [text]},
            {"role": "user", "content": [result]},
        ]
    ) == ["call a unanswered", "result a has no call"]
    assert undefined_tools(
        "anthropic", {"messages": [{"role": "assistant", "content": [call]}], "tools": []}
    ) == ["get_device"]
    assert (
        undefined_tools(
            "anthropic",
            {
                "messages": [{"role": "assistant", "content": [call]}],
                "tools": [{"name": "get_device"}],
            },
        )
        == []
    )
    oai_call = {"id": "a", "type": "function", "function": {"name": "n", "arguments": "{}"}}
    assert undefined_tools(
        "openai", {"messages": [{"role": "assistant", "content": None, "tool_calls": [oai_call]}]}
    ) == ["n"]
    assert (
        undefined_tools(
            "openai",
            {
                "messages": [{"role": "assistant", "content": None, "tool_calls": [oai_call]}],
                "tools": [{"type": "function", "function": {"name": "n"}}],
            },
        )
        == []
    )
    assert (
        openai_unpaired(
            [
                {"role": "user", "content": "q"},
                {"role": "assistant", "content": None, "tool_calls": [oai_call]},
                {"role": "tool", "tool_call_id": "a", "content": "{}"},
                {"role": "assistant", "content": "x"},
            ]
        )
        == []
    )
    assert openai_unpaired(
        [
            {"role": "assistant", "content": "x", "tool_calls": [oai_call]},
            {"role": "user", "content": "q"},
        ]
    ) == ["call a unanswered"]
    assert openai_unpaired(
        [{"role": "assistant", "content": "x"}, {"role": "tool", "tool_call_id": "a"}]
    ) == ["result a has no call"]


# --- The turns --------------------------------------------------------------------

GET = ("toolu_first", "get_device", {"device_id": str(DEVICE)})
DANGLING = [
    ("toolu_late_1", "get_device", {"device_id": str(DEVICE)}),
    ("toolu_late_2", "get_device_ports", {"device_id": str(DEVICE)}),
]

# Each exit: the stop reason of the loop-ending reply, and the iteration cap.
EXITS = {
    "end_turn": ("end_turn", 8),
    "max_tokens": ("max_tokens", 8),
    "other": ("other", 8),
    "iteration_cap": ("end_turn", 1),
    "iteration_cap_tool_use": ("tool_use", 1),
}
ROUTES = ["assistant", "assistant/stream"]


async def _post(path: str, user: uuid.UUID, body: dict) -> tuple[int, dict]:
    """(status, the turn's body): the `done` frame's when streamed, an `error` frame's
    message as {"error": ...} when the stream failed."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/reservations/{RESERVATION_ID}/{path}",
            json=body,
            headers={"Authorization": f"Bearer {_token(user)}"},
        )
    if path == "assistant" or resp.status_code != 200:
        return resp.status_code, resp.json()
    *_, last = resp.text.strip().split("\n\n")
    event, data = last.splitlines()
    payload = json.loads(data[len("data: ") :])
    if event == "event: error":
        return 502, {"error": payload["message"]}
    return 200, payload


async def _stored(conversation_id: str) -> list[tuple[MessageRole, list[dict]]]:
    async with _Session() as db:
        rows = (
            await db.execute(
                select(AssistantMessage)
                .where(AssistantMessage.conversation_id == uuid.UUID(conversation_id))
                .order_by(AssistantMessage.position)
            )
        ).scalars()
        return [(row.role, row.content_blocks) for row in rows]


def _call_ids(wire_name: str, messages: list[dict]) -> list[str]:
    if wire_name == "anthropic":
        return [
            b["id"]
            for m in messages
            if isinstance(m["content"], list)
            for b in m["content"]
            if b["type"] == "tool_use"
        ]
    return [c["id"] for m in messages for c in m.get("tool_calls") or []]


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("path", ROUTES)
@pytest.mark.parametrize("exit_name", sorted(EXITS))
async def test_a_turn_ended_by_a_reply_holding_tool_calls_replays(
    harness, monkeypatch, wire_name, path, exit_name
):
    stop, cap = EXITS[exit_name]
    monkeypatch.setattr(settings, "assistant_max_tool_iterations", cap)
    wire = WIRES[wire_name](
        [
            (None, [GET], "tool_use"),
            (ANSWER, DANGLING, stop),
            (NEXT_ANSWER, [], "end_turn"),
        ]
    )
    provider = wire.provider()
    app.dependency_overrides[get_ai_client] = lambda: AIClient(provider=provider, max_tokens=64)
    user = uuid.uuid4()

    status, first = await _post(path, user, {"question": "how is r1?"})

    assert status == 200, first
    assert first["answer"] == ANSWER
    assert [(c["name"], c["error"]) for c in first["tool_calls"]] == [("get_device", None)]
    # Only the first call ran: the loop-ending reply's calls reach no handler.
    assert [p for p in harness if p.endswith(f"/devices/{DEVICE}")] == [f"GET /devices/{DEVICE}"]
    # Every request defines the tools: the loop's, and the closing call the same ones
    # with the tool choice of none (AI-LOOP-3).
    assert wire.requests[0]["tools"]
    assert all(r["tools"] == wire.requests[0]["tools"] for r in wire.requests)
    closing_choice = wire.requests[1].get("tool_choice")
    if exit_name.startswith("iteration_cap"):
        assert closing_choice == NONE_CHOICE[wire_name]
    else:
        assert closing_choice == (None if wire_name == "anthropic" else "auto")
    stored = await _stored(first["conversation_id"])
    assert [role for role, _ in stored] == [
        MessageRole.USER,
        MessageRole.ASSISTANT,
        MessageRole.TOOL,
        MessageRole.ASSISTANT,
    ]
    assert [b.get("id") for b in stored[1][1] if b["type"] == "tool_use"] == ["toolu_first"]
    assert stored[3][1] == [{"type": "text", "text": ANSWER}]

    status, second = await _post(
        path, user, {"question": "and now?", "conversation_id": first["conversation_id"]}
    )

    assert status == 200, second
    assert second["answer"] == NEXT_ANSWER
    resent = wire.requests[-1]["messages"]
    checker = anthropic_unpaired if wire_name == "anthropic" else openai_unpaired
    assert checker(resent) == []
    assert _call_ids(wire_name, resent) == ["toolu_first"]
    assert len(wire.requests) == 3
    assert [undefined_tools(wire_name, r) for r in wire.requests] == [[], [], []]


async def _store_conversation(user: uuid.UUID, rows) -> str:
    async with _Session() as db:
        conv = AssistantConversation(
            user_id=user, reservation_id=RESERVATION_ID, seed_block="<reservation/>", turn_count=2
        )
        db.add(conv)
        await db.flush()
        for position, (role, blocks) in enumerate(rows):
            db.add(
                AssistantMessage(
                    conversation_id=conv.id,
                    role=role,
                    content_blocks=_blocks_to_json(blocks),
                    position=position,
                )
            )
        await db.commit()
        return str(conv.id)


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("path", ROUTES)
async def test_a_conversation_stored_with_an_unanswered_call_replays(harness, wire_name, path):
    """Rows stored before the fix: a paired call, then a reply that ended the loop
    still holding two calls, then a later paired turn. The resent history keeps both
    paired calls and their results as stored, drops the two unanswered calls, and
    the rows are not changed."""
    user = uuid.uuid4()
    first_call = ToolUseBlock(id="toolu_first", name="get_device", input={"device_id": "d"})
    later_call = ToolUseBlock(id="toolu_later", name="get_device", input={"device_id": "d"})
    rows = [
        (MessageRole.USER, [TextBlock(text="<reservation/> how is r1?")]),
        (MessageRole.ASSISTANT, [TextBlock(text="Looking."), first_call]),
        (
            MessageRole.TOOL,
            [ToolResultBlock(tool_use_id="toolu_first", content='{"name": "r1"}')],
        ),
        (
            MessageRole.ASSISTANT,
            [
                TextBlock(text=ANSWER),
                ToolUseBlock(id="toolu_old_1", name="get_device", input={"device_id": "d"}),
                ToolUseBlock(id="toolu_old_2", name="get_device_ports", input={"device_id": "d"}),
            ],
        ),
        (MessageRole.USER, [TextBlock(text="and the ports?")]),
        (MessageRole.ASSISTANT, [later_call]),
        (
            MessageRole.TOOL,
            [ToolResultBlock(tool_use_id="toolu_later", content='{"name": "r1"}')],
        ),
        (MessageRole.ASSISTANT, [TextBlock(text="Ports are fine.")]),
    ]
    conversation_id = await _store_conversation(user, rows)
    before = await _stored(conversation_id)
    wire = WIRES[wire_name]([(NEXT_ANSWER, [], "end_turn")])
    provider = wire.provider()
    app.dependency_overrides[get_ai_client] = lambda: AIClient(provider=provider, max_tokens=64)

    status, body = await _post(
        path, user, {"question": "and now?", "conversation_id": conversation_id}
    )

    assert status == 200, body
    resent = wire.requests[-1]["messages"]
    checker = anthropic_unpaired if wire_name == "anthropic" else openai_unpaired
    assert checker(resent) == []
    assert _call_ids(wire_name, resent) == ["toolu_first", "toolu_later"]
    assert undefined_tools(wire_name, wire.requests[-1]) == []
    if wire_name == "anthropic":
        assert resent[1]["content"][0] == {"type": "text", "text": "Looking."}
        assert resent[3]["content"] == [{"type": "text", "text": ANSWER}]
    else:
        assert resent[2]["content"] == "Looking."
        assert resent[4] == {"role": "assistant", "content": ANSWER}
    assert (await _stored(conversation_id))[: len(before)] == before
