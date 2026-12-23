"""Issue #1914, functional: a tool call nested too deep, through both assistant routes.

POST /reservations/{id}/assistant and its streaming twin run the real AIClient loop
against a scripted provider (no model is called) and the real ToolDispatcher, whose
HTTP client is a mock transport standing in for reservations and inventory. The
script calls the write tool propose_config_change (a real side effect, #871), then
get_device with an argument nested past the bound, then answers. The deep call must be
refused before its handler runs, the model must read the refusal on its next call,
the turn must be stored (a placeholder in place of the deep input), and the stored
turn must replay. The loop itself must keep the placeholder: the persistence backstop
of AI-TOOL-14 never logs, so a loop that kept the input as sent cannot pass here on
the backstop's work. A second script sends propose_config_change a `config_payload`
at the bound, which runs and reaches inventory whole, and one level past it, which is
refused with no request.
"""

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import jwt
import pytest
from app import config as config_module
from app.config import settings
from app.database import Base, engine
from app.main import app
from app.models.conversation import AssistantMessage, MessageRole
from app.routes.reservation_assistant import get_reservation_seed_dep
from app.services.ai_client import AIClient, get_ai_client
from app.services.llm_provider import (
    ProviderResponse,
    StreamDone,
    TextBlock,
    TextDelta,
    ToolResultBlock,
    ToolUseBlock,
    Usage,
)
from app.services.providers.anthropic_provider import _message_to_anthropic
from app.services.providers.openai_provider import _message_to_openai
from app.services.reservation_context import ReservationSeed
from app.services.tools import ToolDispatcher
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

RESERVATION_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
DEVICE = uuid.UUID("33333333-3333-3333-3333-333333333333")
TEMPLATE_ID = "70000000-0000-4000-8000-000000000001"
VERSION_ID = "cccccccc-cccc-cccc-cccc-cccccccccccc"

# Pinned literally (AI-TOOL-14), not read from the product.
REFUSAL = (
    "an argument of get_device is nested deeper than 63 levels; call it again with a flatter value"
)
WRITE_REFUSAL = (
    "an argument of propose_config_change is nested deeper than 63 levels; "
    "call it again with a flatter value"
)
PLACEHOLDER = {
    "withheld": True,
    "note": (
        "HERD withheld this tool call's input because an argument of it is nested "
        "deeper than 63 levels."
    ),
}
BACKSTOP_WARNING = "ai_tool_input_withheld_at_persistence"
FINAL_ANSWER = "The hostname change is proposed; the other lookup was refused."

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
    monkeypatch.setattr(settings, "ai_write_tools_enabled", True)
    yield
    app.dependency_overrides.clear()


def _token(sub: uuid.UUID) -> str:
    payload = {
        "sub": str(sub),
        "role": "user",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
    }
    return jwt.encode(
        payload, config_module.settings.secret_key, algorithm=config_module.settings.algorithm
    )


def _nested(levels: int) -> dict:
    """An object nested exactly `levels` deep, the object itself level 1."""
    chain: dict = {}
    for _ in range(levels - 1):
        chain = {"k": chain}
    return chain


def _deep_input(levels: int) -> dict:
    """A get_device input whose `nest` argument nests exactly `levels` deep."""
    return {"device_id": str(DEVICE), "nest": _nested(levels)}


def _payload(levels: int) -> dict:
    """A config_payload nested exactly `levels` deep, the payload itself level 1."""
    return {"hostname": "r1-new", "nest": _nested(levels - 1)}


def test_the_builders_count_the_outermost_object_as_level_one():
    assert _nested(1) == {}
    assert _deep_input(2) == {"device_id": str(DEVICE), "nest": {"k": {}}}
    assert _payload(3) == {"hostname": "r1-new", "nest": {"k": {}}}


def _upstream(seen: list[str], posted: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        if request.method == "POST":
            posted.append(json.loads(request.content))
        path = request.url.path
        if request.method == "GET" and path.endswith(f"/{RESERVATION_ID}"):
            return httpx.Response(
                200, json={"id": str(RESERVATION_ID), "device_ids": [str(DEVICE)]}
            )
        if request.method == "GET" and path.endswith(f"/devices/{DEVICE}"):
            return httpx.Response(
                200, json={"id": str(DEVICE), "name": "r1", "template_id": TEMPLATE_ID}
            )
        if request.method == "GET" and path.endswith(f"/templates/{TEMPLATE_ID}"):
            return httpx.Response(
                200,
                json={
                    "id": TEMPLATE_ID,
                    "template_type": "device",
                    "sections": [{"name": "s", "fields": [{"key": "hostname", "type": "string"}]}],
                },
            )
        if request.method == "POST" and path.endswith(f"/devices/{DEVICE}/config-versions"):
            return httpx.Response(201, json={"id": VERSION_ID, "version_number": 1})
        return httpx.Response(404)

    return handler


class _Scripted:
    """Write, then a call nested `levels` deep, then the answer. Records each call."""

    def __init__(self, levels: int) -> None:
        self.levels = levels
        self.calls: list[dict] = []

    def _reply(self) -> ProviderResponse:
        step = len(self.calls)
        if step == 1:
            content = [
                TextBlock(text="Proposing the change."),
                ToolUseBlock(
                    id="toolu_w",
                    name="propose_config_change",
                    input={
                        "device_id": str(DEVICE),
                        "config_payload": {"hostname": "r1-new"},
                        "description": "rename",
                    },
                ),
            ]
            return ProviderResponse(content, "tool_use", Usage(5, 5), "scripted")
        if step == 2:
            content = [
                ToolUseBlock(id="toolu_d", name="get_device", input=_deep_input(self.levels))
            ]
            return ProviderResponse(content, "tool_use", Usage(5, 5), "scripted")
        return ProviderResponse([TextBlock(text=FINAL_ANSWER)], "end_turn", Usage(5, 5), "scripted")

    async def call(self, **kwargs):
        self.calls.append(kwargs)
        return self._reply()


class _ScriptedStreaming(_Scripted):
    """The same script through the provider's native streaming path."""

    async def call_stream(self, **kwargs):
        self.calls.append(kwargs)
        response = self._reply()
        for block in response.content:
            if isinstance(block, TextBlock):
                yield TextDelta(text=block.text)
        yield StreamDone(response=response)


class _ScriptedWrite:
    """propose_config_change with a config_payload nested `levels` deep, then the
    answer; streams each reply when `streaming`. Records each call."""

    def __init__(self, levels: int) -> None:
        self.levels = levels
        self.calls: list[dict] = []

    def _reply(self) -> ProviderResponse:
        if len(self.calls) == 1:
            call = ToolUseBlock(
                id="toolu_w",
                name="propose_config_change",
                input={
                    "device_id": str(DEVICE),
                    "config_payload": _payload(self.levels),
                    "description": "rename",
                },
            )
            return ProviderResponse([call], "tool_use", Usage(5, 5), "scripted")
        return ProviderResponse([TextBlock(text=FINAL_ANSWER)], "end_turn", Usage(5, 5), "scripted")

    async def call(self, **kwargs):
        self.calls.append(kwargs)
        return self._reply()


class _ScriptedWriteStreaming(_ScriptedWrite):
    async def call_stream(self, **kwargs):
        self.calls.append(kwargs)
        response = self._reply()
        for block in response.content:
            if isinstance(block, TextBlock):
                yield TextDelta(text=block.text)
        yield StreamDone(response=response)


@pytest.fixture
def backstop(caplog):
    """The persistence backstop's WARNING, watched: the loop must keep the
    placeholder itself, so a passing turn never logs it."""
    caplog.set_level(logging.WARNING, logger="app.services.conversation_repo")
    yield
    # At teardown `caplog.records` holds the teardown's records only: read the test's.
    logged = [r.getMessage() for r in caplog.get_records("call")]
    assert BACKSTOP_WARNING not in logged


@pytest.fixture
def harness(monkeypatch, backstop):
    """The real dispatcher on a mock upstream, with get_device's handler watched."""
    seen: list[str] = []
    posted: list[dict] = []
    handled: list[dict] = []
    real_init = ToolDispatcher.__init__
    real_get_device = ToolDispatcher._tool_get_device

    def init_with_mock_upstream(self, **kwargs):
        kwargs["http_client"] = httpx.AsyncClient(
            transport=httpx.MockTransport(_upstream(seen, posted))
        )
        real_init(self, **kwargs)
        self._owned_client = True

    async def watched_get_device(self, args):
        handled.append(args)
        return await real_get_device(self, args)

    monkeypatch.setattr(ToolDispatcher, "__init__", init_with_mock_upstream)
    monkeypatch.setattr(ToolDispatcher, "_tool_get_device", watched_get_device)

    async def gather() -> ReservationSeed:
        return ReservationSeed(
            reservation={"id": str(RESERVATION_ID), "status": "ACTIVE"},
            devices=[{"id": str(DEVICE), "name": "r1", "status": "RESERVED"}],
        )

    app.dependency_overrides[get_reservation_seed_dep] = lambda: gather
    return {"seen": seen, "posted": posted, "handled": handled}


def _use(provider) -> None:
    app.dependency_overrides[get_ai_client] = lambda: AIClient(provider=provider, max_tokens=64)


async def _post(path: str, user: uuid.UUID, body: dict) -> httpx.Response:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(
            f"/reservations/{RESERVATION_ID}/{path}",
            json=body,
            headers={"Authorization": f"Bearer {_token(user)}"},
        )


def _sse(text: str) -> list[tuple[str, dict]]:
    frames = []
    for chunk in text.strip().split("\n\n"):
        lines = chunk.splitlines()
        event = lines[0][len("event: ") :]
        frames.append((event, json.loads(lines[1][len("data: ") :])))
    return frames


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


def _assert_the_model_read_the_refusal(provider: _Scripted) -> None:
    """The third provider call carries the deep call as the placeholder and its
    refusal under the same id, and nothing deeper than the placeholder."""
    assert len(provider.calls) == 3
    messages = provider.calls[2]["messages"]
    assistant, results = messages[-2], messages[-1]
    assert assistant.role == "assistant"
    assert assistant.content == [ToolUseBlock(id="toolu_d", name="get_device", input=PLACEHOLDER)]
    assert results.role == "user"
    assert results.content == [
        ToolResultBlock(
            tool_use_id="toolu_d",
            content=json.dumps({"is_error": True, "message": REFUSAL}),
            is_error=True,
        )
    ]


def _assert_the_turn_is_stored(stored) -> None:
    """Seed, the write and its result, the deep call and its refusal, the answer."""
    assert [role for role, _ in stored] == [
        MessageRole.USER,
        MessageRole.ASSISTANT,
        MessageRole.TOOL,
        MessageRole.ASSISTANT,
        MessageRole.TOOL,
        MessageRole.ASSISTANT,
    ]
    write_call = stored[1][1][1]
    assert write_call["name"] == "propose_config_change"
    assert json.loads(stored[2][1][0]["content"])["version_id"] == VERSION_ID
    assert stored[3][1] == [
        {"type": "tool_use", "id": "toolu_d", "name": "get_device", "input": PLACEHOLDER}
    ]
    assert stored[4][1] == [
        {
            "type": "tool_result",
            "tool_use_id": "toolu_d",
            "content": json.dumps({"is_error": True, "message": REFUSAL}),
            "is_error": True,
        }
    ]
    assert stored[5][1] == [{"type": "text", "text": FINAL_ANSWER}]


def _assert_the_tool_calls(tool_calls: list[dict]) -> None:
    assert [(c["name"], c["error"]) for c in tool_calls] == [
        ("propose_config_change", None),
        ("get_device", REFUSAL),
    ]
    assert tool_calls[1]["arguments_summary"] == ""


@pytest.mark.parametrize("levels", [64, 500, 5000])
async def test_buffered_route_refuses_a_deep_call_and_stores_the_turn(harness, levels):
    provider = _Scripted(levels)
    _use(provider)
    user = uuid.uuid4()

    resp = await _post("assistant", user, {"question": "rename r1"})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["answer"] == FINAL_ANSWER
    assert body["incomplete"] is None
    _assert_the_tool_calls(body["tool_calls"])
    assert harness["handled"] == []
    assert "POST /devices/33333333-3333-3333-3333-333333333333/config-versions" in (harness["seen"])
    _assert_the_model_read_the_refusal(provider)
    _assert_the_turn_is_stored(await _stored(body["conversation_id"]))


async def test_buffered_route_runs_a_call_at_the_bound(harness):
    """An argument of 63 levels is within the bound: the handler runs and the input is
    stored as sent."""
    provider = _Scripted(63)
    _use(provider)

    resp = await _post("assistant", uuid.uuid4(), {"question": "rename r1"})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [c["error"] for c in body["tool_calls"]] == [None, None]
    assert harness["handled"] == [_deep_input(63)]
    stored = await _stored(body["conversation_id"])
    assert stored[3][1][0]["input"] == _deep_input(63)
    assert json.loads(stored[4][1][0]["content"])["name"] == "r1"


@pytest.mark.parametrize("provider_class", [_ScriptedStreaming, _Scripted])
@pytest.mark.parametrize("levels", [64, 5000])
async def test_streaming_route_refuses_a_deep_call_and_ends_in_done(
    harness, provider_class, levels
):
    """Both streaming paths: the provider's own call_stream, and the buffered
    fallback for a provider without one."""
    provider = provider_class(levels)
    _use(provider)

    resp = await _post("assistant/stream", uuid.uuid4(), {"question": "rename r1"})

    assert resp.status_code == 200, resp.text
    frames = _sse(resp.text)
    assert [event for event, _ in frames].count("error") == 0
    assert frames[-1][0] == "done"
    done = frames[-1][1]
    assert done["answer"] == FINAL_ANSWER
    assert done["incomplete"] is None
    _assert_the_tool_calls(done["tool_calls"])
    if provider_class is _ScriptedStreaming:
        running = [data for event, data in frames if event == "status" and data["tools"]]
        assert [data["tools"] for data in running] == [["propose_config_change"], ["get_device"]]
    assert harness["handled"] == []
    _assert_the_model_read_the_refusal(provider)
    _assert_the_turn_is_stored(await _stored(done["conversation_id"]))


async def _ask(path: str, provider) -> dict:
    """One turn on `path`; the turn's body (the `done` frame's, when streamed)."""
    _use(provider)
    resp = await _post(path, uuid.uuid4(), {"question": "rename r1"})
    assert resp.status_code == 200, resp.text
    if path == "assistant":
        return resp.json()
    frames = _sse(resp.text)
    assert [event for event, _ in frames].count("error") == 0
    assert frames[-1][0] == "done"
    return frames[-1][1]


WRITE_ROUTES = [
    ("assistant", _ScriptedWrite),
    ("assistant/stream", _ScriptedWriteStreaming),
    ("assistant/stream", _ScriptedWrite),
]


@pytest.mark.parametrize(("path", "provider_class"), WRITE_ROUTES)
async def test_a_config_payload_at_the_bound_reaches_inventory_whole(harness, path, provider_class):
    """A config_payload of 63 levels, which inventory takes as a configuration
    version's `config`, is not refused: the POST carries it whole, and the turn keeps
    the call's input as sent."""
    provider = provider_class(63)

    body = await _ask(path, provider)

    assert [(c["name"], c["error"]) for c in body["tool_calls"]] == [
        ("propose_config_change", None)
    ]
    assert harness["posted"] == [{"config": _payload(63), "description": "rename"}]
    stored = await _stored(body["conversation_id"])
    assert [role for role, _ in stored] == [
        MessageRole.USER,
        MessageRole.ASSISTANT,
        MessageRole.TOOL,
        MessageRole.ASSISTANT,
    ]
    assert stored[1][1][0]["input"]["config_payload"] == _payload(63)
    assert json.loads(stored[2][1][0]["content"])["version_id"] == VERSION_ID
    resent = provider.calls[1]["messages"][-2]
    assert resent.content[0].input["config_payload"] == _payload(63)


@pytest.mark.parametrize(("path", "provider_class"), WRITE_ROUTES)
async def test_a_config_payload_past_the_bound_is_refused_with_no_request(
    harness, path, provider_class
):
    provider = provider_class(64)

    body = await _ask(path, provider)

    assert [(c["name"], c["arguments_summary"], c["error"]) for c in body["tool_calls"]] == [
        ("propose_config_change", "", WRITE_REFUSAL)
    ]
    assert harness["seen"] == []
    stored = await _stored(body["conversation_id"])
    assert stored[1][1] == [
        {"type": "tool_use", "id": "toolu_w", "name": "propose_config_change", "input": PLACEHOLDER}
    ]
    assert json.loads(stored[2][1][0]["content"]) == {"is_error": True, "message": WRITE_REFUSAL}
    resent = provider.calls[1]["messages"][-2]
    assert resent.content == [
        ToolUseBlock(id="toolu_w", name="propose_config_change", input=PLACEHOLDER)
    ]


class _AnswerOnly:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def call(self, **kwargs):
        self.calls.append(kwargs)
        return ProviderResponse([TextBlock(text="Noted.")], "end_turn", Usage(5, 5), "scripted")


def _anthropic_pairs(messages) -> None:
    """Each tool_use is an object input answered in the very next message."""
    wire = [_message_to_anthropic(m) for m in messages]
    for index, message in enumerate(wire):
        for block in message["content"]:
            if block["type"] == "tool_use":
                assert isinstance(block["input"], dict)
                following = wire[index + 1]
                assert following["role"] == "user"
                assert block["id"] in [
                    b["tool_use_id"] for b in following["content"] if b["type"] == "tool_result"
                ]


def _openai_pairs(messages) -> None:
    """Each tool call's arguments decode to an object and a tool message answers it."""
    wire = [item for m in messages for item in _message_to_openai(m)]
    for index, message in enumerate(wire):
        for call in message.get("tool_calls") or []:
            assert isinstance(json.loads(call["function"]["arguments"]), dict)
            answered = [m.get("tool_call_id") for m in wire[index + 1 :] if m["role"] == "tool"]
            assert call["id"] in answered


async def test_the_stored_turn_replays_to_each_provider(harness):
    provider = _Scripted(5000)
    _use(provider)
    user = uuid.uuid4()
    first = await _post("assistant", user, {"question": "rename r1"})
    assert first.status_code == 200, first.text
    conversation_id = first.json()["conversation_id"]

    replay = _AnswerOnly()
    _use(replay)
    second = await _post(
        "assistant", user, {"question": "and now?", "conversation_id": conversation_id}
    )

    assert second.status_code == 200, second.text
    messages = replay.calls[0]["messages"]
    tool_uses = [b for m in messages for b in m.content if isinstance(b, ToolUseBlock)]
    assert [(b.id, b.input) for b in tool_uses][-1] == ("toolu_d", PLACEHOLDER)
    _anthropic_pairs(messages)
    _openai_pairs(messages)
