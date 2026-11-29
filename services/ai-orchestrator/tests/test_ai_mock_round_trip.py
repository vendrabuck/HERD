"""This service's AI paths against the test stacks' AI mock, over real HTTP (issue #1408).

The gate, CI, and nightly stacks point the ai-orchestrator at infra/ai-mock/ai_mock.py
(docker-compose.ai-mock.yml). These tests start that same module on a loopback port and
drive it through this service's own provider classes and AIClient, with each provider's
real SDK on the wire, so a change on either side that would break the stack tests
fails here first, with no stack: the SDK request shape the mock reads, the response
shape the SDK parses, the forced tool calls of generate, classify, and identity, the
assistant's tool loop, and streaming.

Streaming is where the two providers differ, and why the stacks run the mock in
Anthropic mode: the Anthropic provider streams natively (the answer arrives as
several token events), the OpenAI provider has no `call_stream` and falls back to
one token event carrying the whole answer.
"""

from __future__ import annotations

import importlib.util
import io
import sys
import tarfile
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
import pytest
from app import config as config_module
from app.database import Base, engine
from app.main import app
from app.routes.generate import _inventory_provider
from app.schemas.generate import GenerateResponse
from app.services import generator as generator_module
from app.services.ai_client import AIClient, AIError, AssistantDone, AssistantToken, get_ai_client
from app.services.inventory_client import InventorySummary
from app.services.llm_provider import Message, TextBlock
from app.services.providers.anthropic_provider import AnthropicProvider
from app.services.providers.openai_provider import OpenAICompatProvider
from app.services.purpose_classifier import classify_purpose

_MOCK_PATH = Path(__file__).resolve().parents[3] / "infra" / "ai-mock" / "ai_mock.py"
_spec = importlib.util.spec_from_file_location("herd_ai_mock_round_trip", _MOCK_PATH)
ai_mock = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ai_mock
_spec.loader.exec_module(ai_mock)

DEVICE = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def mock_port():
    server = ai_mock.MockServer(("127.0.0.1", 0))
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


@pytest.fixture(params=["anthropic", "openai_compat"])
async def provider(request, mock_port):
    if request.param == "anthropic":
        built = AnthropicProvider(
            api_key="", model=ai_mock.MODEL, base_url=f"http://127.0.0.1:{mock_port}"
        )
    else:
        built = OpenAICompatProvider(
            api_key="", base_url=f"http://127.0.0.1:{mock_port}/v1", model=ai_mock.MODEL
        )
    yield request.param, built
    await built._client.close()


@pytest.fixture
def ai(provider):
    return AIClient(provider=provider[1], max_tokens=1024)


class _Dispatcher:
    """Answers get_device with a fixed device and records every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def dispatch(self, name: str, args: dict) -> dict:
        self.calls.append((name, args))
        return {"content": '{"name": "mock-round-trip-device"}', "is_error": False}


async def test_generate_gets_one_device_of_the_first_available_template(ai):
    inventory = InventorySummary(
        {"b-switch": 0, "c-router": 2, "a-firewall": 1},
        {"b-switch": "1", "c-router": "2", "a-firewall": "3"},
        {"a-firewall": ("Acme", "F1")},
    )
    raw, usage = await ai.propose_topology(
        inventory_block=inventory.to_prompt_block(),
        user_prompt="a lab",
        file_context="=== FILE: notes.txt ===\nHERDMARK-ROUND-TRIP",
        template_names=sorted(inventory.template_names),
    )
    proposal = GenerateResponse.model_validate(raw)
    assert [(d.role, d.template_name) for d in proposal.devices] == [
        ("mock-device-1", "a-firewall")
    ]
    assert proposal.edges == []
    assert proposal.notes == (
        "herd-ai-mock saw 1 attached file(s): notes.txt; markers: HERDMARK-ROUND-TRIP"
    )
    assert usage.input_tokens > 0 and usage.output_tokens > 0


async def test_classify_gets_the_category_the_purpose_names(ai):
    categories = ["other", "qa_regression", "training"]
    result, usage = await classify_purpose(
        ai,
        categories=categories,
        signals_block="<purpose_text>weekly qa_regression pass</purpose_text>",
    )
    assert result == {
        "distribution": [
            {"category": "qa_regression", "probability": 0.8},
            {"category": "other", "probability": 0.2},
            {"category": "training", "probability": 0.0},
        ],
        "rationale": "herd-ai-mock: the purpose text names qa_regression",
    }
    assert usage.input_tokens > 0


async def test_identity_gets_the_fixed_identity(ai):
    result, _usage = await ai.suggest_template_identity(name="EX4300", description="a switch")
    assert result == {
        "vendor": "HERD AI Mock",
        "model": "EX4300",
        "part_number": None,
        "confidence": "low",
        "reasoning": "herd-ai-mock: a fixed identity for every template",
    }


async def test_the_assistant_loop_dispatches_the_scripted_call_and_answers_from_its_result(ai):
    dispatcher = _Dispatcher()
    question = (
        f"<reservation>seed</reservation>\n\n<question>\nherd-ai-mock:read {DEVICE}\n</question>"
    )
    result = await ai.answer_reservation_question_with_tools(
        messages=[Message(role="user", content=[TextBlock(text=question)])],
        dispatcher=dispatcher,
    )
    assert dispatcher.calls == [("get_device", {"device_id": DEVICE})]
    assert result.answer == "herd-ai-mock answer: the device is named mock-round-trip-device"
    assert result.iteration == 2
    assert result.stop_reason == "end_turn"


async def test_an_unscripted_request_is_an_ai_error(ai):
    with pytest.raises(AIError):
        await ai.draft_recipe(prompt="a recipe")


async def test_streaming_arrives_in_pieces_only_from_the_anthropic_provider(provider, ai):
    name, _built = provider
    events = [
        event
        async for event in ai.answer_reservation_question_streaming(
            messages=[Message(role="user", content=[TextBlock(text="hello")])],
            dispatcher=_Dispatcher(),
        )
    ]
    tokens = [e.text for e in events if isinstance(e, AssistantToken)]
    assert "".join(tokens) == ai_mock.DEFAULT_ANSWER
    assert isinstance(events[-1], AssistantDone)
    assert events[-1].result.answer == ai_mock.DEFAULT_ANSWER
    if name == "anthropic":
        assert len(tokens) == len(ai_mock.DEFAULT_ANSWER.split())
    else:
        assert len(tokens) == 1


# --- The generate route, in process, with the mock as its provider -----------------


@pytest.fixture
async def generate_on_the_mock(mock_port, monkeypatch):
    """POST /generate through the real app: auth, the upload reader, the generator, and
    the Anthropic provider against the mock; only inventory and cabling are canned (one
    template with one available device, everything cabled)."""
    monkeypatch.setattr(config_module.settings, "ai_base_url", f"http://127.0.0.1:{mock_port}")
    monkeypatch.setattr(config_module.settings, "ai_provider", "anthropic")
    provider = AnthropicProvider(
        api_key="", model=ai_mock.MODEL, base_url=f"http://127.0.0.1:{mock_port}"
    )
    app.dependency_overrides[get_ai_client] = lambda: AIClient(provider=provider, max_tokens=1024)

    async def _inventory() -> InventorySummary:
        return InventorySummary({"mock-template": 1}, {"mock-template": "tpl-1"})

    app.dependency_overrides[_inventory_provider] = lambda: _inventory

    async def _devices(token, template_id, count):
        return [{"id": "dev-1", "name": "dev-1", "template_id": template_id, "status": "AVAILABLE"}]

    async def _pathfind(token, pairs):
        return {}

    monkeypatch.setattr(generator_module, "fetch_available_devices", _devices)
    monkeypatch.setattr(generator_module, "fetch_pathfind_batch", _pathfind)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    token = jwt.encode(
        {
            "sub": str(uuid.uuid4()),
            "role": "user",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        },
        config_module.settings.secret_key,
        algorithm=config_module.settings.algorithm,
    )
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

        async def post(files):
            return await client.post(
                "/generate",
                data={"prompt": "a lab"},
                files=[("files", f) for f in files],
                headers={"Authorization": f"Bearer {token}"},
            )

        yield post
    app.dependency_overrides.clear()
    await provider._client.close()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _tgz(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


async def test_generate_route_sends_the_uploaded_text_to_the_mock(generate_on_the_mock):
    """The in-process twin of tests/integration/test_ai_generate_uploads.py: the text
    of each upload reaches the provider, which the mock proves by echoing the file
    names and the HERDMARK tokens, and the proposal resolves onto the canned device."""
    resp = await generate_on_the_mock(
        [
            ("bundle.tgz", _tgz("show/version.txt", b"HERDMARK-TGZ-1\n"), "application/gzip"),
            ("notes.txt", b"see HERDMARK-TXT-2", "text/plain"),
        ]
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["notes"] == (
        "herd-ai-mock saw 2 attached file(s): bundle.tgz, notes.txt; "
        "markers: HERDMARK-TGZ-1, HERDMARK-TXT-2"
    )
    assert [(d["role"], d["template_name"], d["device"]["id"]) for d in body["devices"]] == [
        ("mock-device-1", "mock-template", "dev-1")
    ]
    assert [f["filename"] for f in body["file_summaries"]] == ["bundle.tgz", "notes.txt"]
