"""Issue #1950, functional: the four structured routes on a model that refuses a forced
tool choice, and on one that accepts it (AI-PROV-21).

Each route runs through the service's test client with the real AIClient and the real
provider classes, AnthropicProvider and OpenAICompatProvider, whose SDK client is a
scripted stand-in that records every request exactly as the provider hands it to the
SDK (the wire format). A "refusing" stand-in answers a forced tool choice the way the
Anthropic API documents for Claude Opus 5.5, Sonnet 5.5, Fable 5.1 and 5.2, and Mythos
5.1 and 5.2: the SDK's own BadRequestError for a 400 `invalid_request_error` with the
message `tool_choice: type "tool" and "any" are not supported for this model.`
(https://platform.claude.com/docs/en/api/errors, "Forced tool use not supported"). An
"accepting" stand-in answers it.

The routes: POST /generate, POST /templates/suggest-identity, POST /recipes/draft, and
both purpose routes (POST /classify-purpose/preview, POST /internal/classify-purpose).
Each answers its structured result on both models, and a model that answers in text
under auto, twice, ends in the route's existing 502 with its existing text.

Issue #2634 (AI-PROV-23), on the same routes and the refinement of a stored recipe draft: a
reply that was cut answers the route's own sentence after one request, stores nothing, and its
tokens are booked. The device plans' routes hold the same in their own files.
"""

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import anthropic
import httpx2
import jwt
import openai
import pytest
from app import config as config_module
from app.database import AsyncSessionLocal, Base, engine
from app.main import app
from app.routes.generate import _inventory_provider
from app.routes.purpose_classification import AI_CLASSIFICATION_CUT_DETAIL
from app.routes.recipes import RECIPE_DRAFT_CUT_DETAIL, RECIPE_REFINE_CUT_DETAIL
from app.routes.template_identity import AI_SUGGESTION_CUT_DETAIL
from app.services import generator as generator_module
from app.services import purpose_signals
from app.services.ai_client import (
    STRUCTURED_CALL_INSTRUCTION,
    STRUCTURED_CALL_REMINDER,
    AIClient,
    get_ai_client,
)
from app.services.inventory_client import InventorySummary
from app.services.providers.anthropic_provider import AnthropicProvider
from app.services.providers.openai_provider import OpenAICompatProvider
from app.services.purpose_classifier import NO_USABLE_DISTRIBUTION_DETAIL
from app.services.recipe_author import (
    RECIPE_DRAFT_UNREADABLE_DETAIL,
    RECIPE_REFINE_UNREADABLE_DETAIL,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

REFUSAL = 'tool_choice: type "tool" and "any" are not supported for this model.'
CATEGORIES = ["other", "qa_regression"]
GOOD_REPORT = {
    "valid": True,
    "structural": {"passed": True, "errors": []},
    "policy": {"passed": True, "errors": []},
    "schema": {"present": False, "schema": None, "error": None},
    "dry_run": {"passed": True, "methods": [], "error": None},
}


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    settings = config_module.settings
    monkeypatch.setattr(settings, "ai_api_key", "sk-ant-fake")
    monkeypatch.setattr(settings, "ai_recipe_authoring_enabled", True)
    monkeypatch.setattr(settings, "ai_purpose_classification_enabled", True)
    monkeypatch.setattr(settings, "internal_api_token", "internal-test-token")

    async def _inventory() -> InventorySummary:
        return InventorySummary({"mock-template": 1}, {"mock-template": "tpl-1"})

    async def _devices(token, template_id, count):
        return [{"id": "dev-1", "name": "dev-1", "template_id": template_id, "status": "AVAILABLE"}]

    async def _pathfind(token, pairs):
        return {}

    async def _preview(**kwargs):
        return "<purpose_text>smoke test</purpose_text>", ["purpose_text"]

    async def _internal(db, **kwargs):
        return "<purpose_text>smoke test</purpose_text>", ["purpose_text"]

    app.dependency_overrides[_inventory_provider] = lambda: _inventory
    monkeypatch.setattr(generator_module, "fetch_available_devices", _devices)
    monkeypatch.setattr(generator_module, "fetch_pathfind_batch", _pathfind)
    monkeypatch.setattr(purpose_signals, "gather_preview_signals", _preview)
    monkeypatch.setattr(purpose_signals, "gather_internal_signals", _internal)
    with patch(
        "app.services.recipe_author.validate_with_execution",
        new=AsyncMock(return_value=GOOD_REPORT),
    ):
        yield
    app.dependency_overrides.clear()


def _token(role: str) -> str:
    payload = {
        "sub": str(uuid.uuid4()),
        "role": role,
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
    }
    settings = config_module.settings
    return jwt.encode(payload, settings.secret_key, algorithm=settings.algorithm)


# --- The routes -------------------------------------------------------------------

PROPOSAL = {
    "purpose": "p",
    "devices": [{"role": "r1", "template_name": "mock-template"}],
    "edges": [],
}
IDENTITY = {"vendor": "Juniper", "model": "EX4300", "confidence": "high", "reasoning": "r"}
RECIPE = {
    "driver_py": "class Driver:\n    pass\n",
    "driver_metadata": {"name": "px", "version": "1.0.0"},
    "explanation": "does the thing",
}
DISTRIBUTION = {
    "distribution": [{"category": "qa_regression", "probability": 1.0}],
    "rationale": "r",
}
INTERNAL_BODY = {
    "reservation_id": str(uuid.uuid4()),
    "categories": CATEGORIES,
    "purpose": "smoke test",
    "user_id": str(uuid.uuid4()),
    "device_ids": [],
    "start_time": datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat(),
    "end_time": datetime(2026, 1, 1, 2, tzinfo=timezone.utc).isoformat(),
    "status": "COMPLETED",
}

# Each route: (tool, tool input the model answers, the request, a check of the 200
# body, the 502 detail of a reply without the call).
ROUTES = {
    "generate": (
        "propose_topology",
        PROPOSAL,
        lambda: {
            "url": "/generate",
            "data": {"prompt": "a lab"},
            "headers": {"Authorization": f"Bearer {_token('user')}"},
        },
        lambda body: body["devices"][0]["template_name"] == "mock-template",
        "AI returned no usable response",
    ),
    "suggest-identity": (
        "suggest_identity",
        IDENTITY,
        lambda: {
            "url": "/templates/suggest-identity",
            "json": {"name": "EX4300"},
            "headers": {"Authorization": f"Bearer {_token('admin')}"},
        },
        lambda body: body == {**IDENTITY, "part_number": None},
        "AI suggestion failed",
    ),
    "recipe-draft": (
        "draft_recipe",
        RECIPE,
        lambda: {
            "url": "/recipes/draft",
            "json": {"prompt": "draft a proxmox clone recipe"},
            "headers": {"Authorization": f"Bearer {_token('admin')}"},
        },
        lambda body: body["valid"] is True and body["driver_py"] == RECIPE["driver_py"],
        "AI recipe drafting failed",
    ),
    "classify-preview": (
        "classify_purpose",
        DISTRIBUTION,
        lambda: {
            "url": "/classify-purpose/preview",
            "json": {"categories": CATEGORIES, "purpose": "smoke test"},
            "headers": {"Authorization": f"Bearer {_token('user')}"},
        },
        lambda body: body["top_category"] == "qa_regression",
        "AI classification failed",
    ),
    "classify-internal": (
        "classify_purpose",
        DISTRIBUTION,
        lambda: {
            "url": "/internal/classify-purpose",
            "json": INTERNAL_BODY,
            "headers": {"X-Internal-Token": "internal-test-token"},
        },
        lambda body: body["top_category"] == "qa_regression" and body["pass"] == "end",
        "AI classification failed",
    ),
}


# --- The scripted SDKs ------------------------------------------------------------


def _refusal(sdk) -> Exception:
    """The error `sdk` raises for the documented 400, built as the SDK builds it."""
    if sdk is anthropic:
        body = {"type": "error", "error": {"type": "invalid_request_error", "message": REFUSAL}}
    else:
        body = {"error": {"message": REFUSAL, "type": "invalid_request_error", "code": None}}
    response = httpx2.Response(
        400, json=body, request=httpx2.Request("POST", "http://wire.test/v1/messages")
    )
    return sdk.BadRequestError("Error code: 400", response=response, body=body)


CUT = "cut"


@dataclass(frozen=True)
class Calls:
    """A reply that calls the offered tool once for each of `inputs`: an object, or the text
    an endpoint had of it. `reason` is the word the provider ends it with."""

    inputs: tuple
    reason: str


class _Wire:
    """One provider's scripted SDK. `refuses` answers a forced choice with the SDK's
    documented 400; every other request gets the next reply of `replies`: True for a
    call of the offered tool with `tool_input`, False for a text answer, CUT for a text
    answer stopped at the output token cap (Anthropic `max_tokens`, OpenAI `length`), and a
    `Calls` for the calls it names."""

    sdk = None

    def __init__(self, *, refuses: bool, replies: list[bool], tool_input: dict) -> None:
        self.refuses = refuses
        self.replies = list(replies)
        self.tool_input = tool_input
        self.requests: list[dict] = []

    def take(self, kwargs: dict, forced: bool) -> bool | str:
        self.requests.append(kwargs)
        if forced and self.refuses:
            raise _refusal(self.sdk)
        return self.replies.pop(0)


class _AnthropicWire(_Wire):
    sdk = anthropic

    def provider(self) -> AnthropicProvider:
        built = AnthropicProvider(api_key="sk-ant-fake", model="claude-opus-5-5")
        built._client = SimpleNamespace(messages=SimpleNamespace(create=self._create))
        return built

    async def _create(self, **kwargs):
        forced = (kwargs.get("tool_choice") or {}).get("type") in ("tool", "any")
        reply = self.take(kwargs, forced)
        calls = reply is True or isinstance(reply, Calls)
        [tool] = kwargs["tools"]
        inputs = reply.inputs if isinstance(reply, Calls) else [self.tool_input]
        content = (
            [
                SimpleNamespace(type="tool_use", id=f"toolu_{n}", name=tool["name"], input=given)
                for n, given in enumerate(inputs)
            ]
            if calls
            else [SimpleNamespace(type="text", text="Here is my answer in prose.")]
        )
        return SimpleNamespace(
            content=content,
            usage=SimpleNamespace(input_tokens=5, output_tokens=5),
            stop_reason=reply.reason
            if isinstance(reply, Calls)
            else "tool_use"
            if calls
            else "max_tokens"
            if reply == CUT
            else "end_turn",
        )


class _OpenAIWire(_Wire):
    sdk = openai

    def provider(self) -> OpenAICompatProvider:
        built = OpenAICompatProvider(api_key="sk-test", base_url=None, model="m")
        built._client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=self._create))
        )
        return built

    async def _create(self, **kwargs):
        forced = isinstance(kwargs.get("tool_choice"), dict)
        reply = self.take(kwargs, forced)
        calls = reply is True or isinstance(reply, Calls)
        [tool] = kwargs["tools"]
        inputs = reply.inputs if isinstance(reply, Calls) else [self.tool_input]
        tool_calls = (
            [
                SimpleNamespace(
                    id=f"call_{n}",
                    type="function",
                    function=SimpleNamespace(
                        name=tool["function"]["name"],
                        arguments=given if isinstance(given, str) else json.dumps(given),
                    ),
                )
                for n, given in enumerate(inputs)
            ]
            if calls
            else None
        )
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=None if calls else "Here is my answer in prose.",
                        tool_calls=tool_calls,
                    ),
                    finish_reason=reply.reason
                    if isinstance(reply, Calls)
                    else "tool_calls"
                    if calls
                    else "length"
                    if reply == CUT
                    else "stop",
                )
            ],
            usage=SimpleNamespace(prompt_tokens=5, completion_tokens=5),
        )


WIRES = {"anthropic": _AnthropicWire, "openai": _OpenAIWire}


def _forced_choice(wire_name: str, tool: str):
    if wire_name == "anthropic":
        return {"type": "tool", "name": tool}
    return {"type": "function", "function": {"name": tool}}


def _user_texts(wire_name: str, request: dict) -> list[str]:
    """The text parts of the request's one user message, as the wire carries them."""
    users = [m for m in request["messages"] if m["role"] == "user"]
    assert len(users) == 1
    [user] = users
    content = user["content"]
    if isinstance(content, str):
        return [content]
    return [part["text"] for part in content]


def _tool_names(wire_name: str, request: dict) -> list[str]:
    if wire_name == "anthropic":
        return [t["name"] for t in request["tools"]]
    return [t["function"]["name"] for t in request["tools"]]


async def _post(spec: dict) -> tuple[int, dict]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        url = spec.pop("url")
        resp = await client.post(url, **spec)
    return resp.status_code, resp.json()


def _refused(route: str, detail: str) -> tuple[int, dict]:
    """The route's 502 with `detail`; the internal purpose route says beside it whose
    failure it is (AI-PURPOSE-14), and every reply here is one the model gave."""
    body = {"detail": detail}
    if route == "classify-internal":
        cut = detail == AI_CLASSIFICATION_CUT_DETAIL
        body["reason"] = "answer_cut" if cut else "answer_unusable"
    return 502, body


def _route_with(wire_name: str, route: str, *, refuses: bool, replies: list[bool]) -> _Wire:
    tool, tool_input, *_ = ROUTES[route]
    wire = WIRES[wire_name](refuses=refuses, replies=replies, tool_input=tool_input)
    provider = wire.provider()
    app.dependency_overrides[get_ai_client] = lambda: AIClient(provider=provider, max_tokens=64)
    return wire


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("route", sorted(ROUTES))
async def test_a_model_that_accepts_a_forced_choice_gets_one_forced_request(wire_name, route):
    tool, _input, request, check, _detail = ROUTES[route]
    wire = _route_with(wire_name, route, refuses=False, replies=[True])

    status, body = await _post(request())

    assert status == 200, body
    assert check(body)
    [only] = wire.requests
    assert only["tool_choice"] == _forced_choice(wire_name, tool)
    assert _tool_names(wire_name, only) == [tool]
    assert not any(t.startswith("Answer by calling") for t in _user_texts(wire_name, only))


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("route", sorted(ROUTES))
async def test_a_model_that_refuses_a_forced_choice_answers_under_auto(wire_name, route):
    tool, _input, request, check, _detail = ROUTES[route]
    wire = _route_with(wire_name, route, refuses=True, replies=[True])

    status, body = await _post(request())

    assert status == 200, body
    assert check(body)
    forced, auto = wire.requests
    assert forced["tool_choice"] == _forced_choice(wire_name, tool)
    # Auto on the wire: Anthropic's default when tools are sent (no field), OpenAI's
    # "auto"; the same one tool; the user text followed by the instruction.
    if wire_name == "anthropic":
        assert "tool_choice" not in auto
    else:
        assert auto["tool_choice"] == "auto"
    assert _tool_names(wire_name, auto) == [tool]
    [user_text] = _user_texts(wire_name, forced)
    instruction = STRUCTURED_CALL_INSTRUCTION.format(tool=tool)
    if wire_name == "anthropic":
        assert _user_texts(wire_name, auto) == [user_text, instruction]
    else:
        # The OpenAI provider joins a message's text blocks with a newline.
        assert _user_texts(wire_name, auto) == [f"{user_text}\n{instruction}"]
    assert {k: v for k, v in auto.items() if k not in ("messages", "tool_choice")} == {
        k: v for k, v in forced.items() if k not in ("messages", "tool_choice")
    }


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("route", sorted(ROUTES))
async def test_a_text_answer_under_auto_is_retried_once(wire_name, route):
    tool, _input, request, check, _detail = ROUTES[route]
    wire = _route_with(wire_name, route, refuses=True, replies=[False, True])

    status, body = await _post(request())

    assert status == 200, body
    assert check(body)
    _forced, _first, retry = wire.requests
    reminder = STRUCTURED_CALL_REMINDER.format(tool=tool)
    assert "\n".join(_user_texts(wire_name, retry)).endswith(reminder)


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("route", sorted(ROUTES))
async def test_text_answers_under_auto_end_in_the_routes_existing_502(wire_name, route):
    """A model that never calls the tool under auto: the route's own fixed 502, the
    same text a forced reply without the call answers, after exactly three requests,
    and the classifier's retry of an unusable answer is not reached (the AIError is
    not an unusable distribution)."""
    _tool, _input, request, _check, detail = ROUTES[route]
    wire = _route_with(wire_name, route, refuses=True, replies=[False, False])

    status, body = await _post(request())

    assert (status, body) == _refused(route, detail)
    assert len(wire.requests) == 3
    assert REFUSAL not in json.dumps(body)


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("route", sorted(ROUTES))
async def test_a_forced_reply_in_text_answers_the_same_502_as_before(wire_name, route):
    """The unchanged path, for comparison: an accepting model answering a forced
    choice in text gets one request and the route's fixed 502."""
    _tool, _input, request, _check, detail = ROUTES[route]
    wire = _route_with(wire_name, route, refuses=False, replies=[False])

    status, body = await _post(request())

    assert (status, body) == _refused(route, detail)
    assert len(wire.requests) == 1


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("route", sorted(ROUTES))
async def test_an_auto_answer_cut_at_the_token_cap_gets_no_retry(wire_name, route):
    """Each SDK's own stop reason for the output cap (Anthropic `max_tokens`, OpenAI
    `length`) ends the call after the first auto request: a retry would send the same
    `max_tokens`. The route says that the answer was cut, after two requests."""
    _tool, _input, request, *_ = ROUTES[route]
    wire = _route_with(wire_name, route, refuses=True, replies=[CUT])

    status, body = await _post(request())

    assert (status, body) == _refused(route, CUT_DETAILS[route])
    assert len(wire.requests) == 2


# --- A reply that is not whole (issue #2634) ----------------------------------------

CUT_DETAILS = {
    "generate": "The AI's answer was too long and was cut off, so no topology was generated. "
    "Ask for a smaller topology.",
    "suggest-identity": "The AI's answer was too long and was cut off, so nothing was "
    "suggested. Enter the vendor and model yourself, or ask an administrator to raise "
    "the limit (AI_MAX_TOKENS, or the model's context window).",
    "recipe-draft": "The AI's answer was too long and was cut off, so no draft was stored. "
    "Ask for a shorter recipe, or ask an administrator to raise the limit "
    "(AI_MAX_TOKENS, or the model's context window).",
    "recipe-refine": "The AI's answer was too long and was cut off, so the draft was not "
    "changed. Ask for a shorter recipe, or ask an administrator to raise the limit "
    "(AI_MAX_TOKENS, or the model's context window).",
    "classify-preview": "The AI's answer was too long and was cut off, so the purpose was not "
    "classified. Ask an administrator to raise the limit (AI_MAX_TOKENS, or the model's "
    "context window).",
}
CUT_DETAILS["classify-internal"] = CUT_DETAILS["classify-preview"]
# Each SDK's words for a reply that met a limit, and for one it says not to use.
LIMITS = {"anthropic": ["max_tokens", "model_context_window_exceeded"], "openai": ["length"]}
WITHHELD = {
    "anthropic": ["refusal", "pause_turn", "schema_enforcement_failed"],
    "openai": ["content_filter"],
}
ENDED = {"anthropic": "tool_use", "openai": "tool_calls"}
# A part of each tool's answer that reads as a shorter one.
SHORTER = {
    "propose_topology": {**PROPOSAL, "edges": []},
    "suggest_identity": {**IDENTITY, "reasoning": "Because the"},
    "draft_recipe": {"driver_py": "class Driver:\n"},
    "classify_purpose": {"distribution": [{"category": "other", "probability": 0.2}]},
}


def test_the_sentences_are_the_ones_the_routes_answer():
    assert CUT_DETAILS == {
        "generate": generator_module.AI_ANSWER_CUT_DETAIL,
        "suggest-identity": AI_SUGGESTION_CUT_DETAIL,
        "recipe-draft": RECIPE_DRAFT_CUT_DETAIL,
        "recipe-refine": RECIPE_REFINE_CUT_DETAIL,
        "classify-preview": AI_CLASSIFICATION_CUT_DETAIL,
        "classify-internal": AI_CLASSIFICATION_CUT_DETAIL,
    }


async def _stored() -> tuple[dict[str, list], int]:
    """Every row of every table but the tokens', and the tokens booked."""
    rows, tokens = {}, 0
    async with AsyncSessionLocal() as db:
        for table in Base.metadata.sorted_tables:
            found = [tuple(row) for row in (await db.execute(select(table))).all()]
            if table.name == "ai_usage":
                columns = [column.name for column in table.columns]
                booked = [dict(zip(columns, row, strict=True)) for row in found]
                tokens = sum(row["input_tokens"] + row["output_tokens"] for row in booked)
            else:
                rows[table.name] = sorted(map(repr, found))
    return rows, tokens


async def _request_of(wire_name: str, route: str, replies: list) -> tuple[_Wire, dict]:
    """The stand-in that answers `replies`, and the request of `route`. A refinement first
    drafts a recipe that passes, through the route."""
    if route != "recipe-refine":
        return _route_with(wire_name, route, refuses=False, replies=replies), ROUTES[route][2]()
    wire = _route_with(wire_name, "recipe-draft", refuses=False, replies=[True, *replies])
    request = ROUTES["recipe-draft"][2]()
    status, draft = await _post(dict(request))
    assert (status, draft["valid"]) == (200, True)
    wire.requests.clear()
    url = f"/recipes/draft/{draft['draft_id']}/refine"
    return wire, {**request, "url": url, "json": {"feedback": "add TLS"}}


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("route", sorted(CUT_DETAILS))
async def test_a_cut_call_is_one_request_one_sentence_and_nothing_stored(
    wire_name, route, monkeypatch, caplog
):
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 10**6)
    tool, whole, *_ = ROUTES["recipe-draft" if route == "recipe-refine" else route]
    for reason in LIMITS[wire_name]:
        for given in (whole, SHORTER[tool], {}, json.dumps(whole)[:-5]):
            # Were the model asked again, it would give the whole answer.
            replies = [Calls((given,), reason), True]
            wire, request = await _request_of(wire_name, route, replies)
            before, spent = await _stored()
            status, body = await _post(request)
            assert (status, body) == _refused(route, CUT_DETAILS[route]), (reason, given)
            assert len(wire.requests) == 1
            after, booked = await _stored()
            assert after == before
            assert booked - spent == 10
    assert "class Driver" not in caplog.text and "Juniper" not in caplog.text


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("route", sorted(CUT_DETAILS))
async def test_a_reply_withheld_or_with_two_answers_is_the_routes_502(
    wire_name, route, monkeypatch
):
    """The existing sentence: nothing was too long. One request, and nothing stored."""
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 10**6)
    tool, whole, _request, _check, detail = ROUTES[
        "recipe-draft" if route == "recipe-refine" else route
    ]
    not_answers = [Calls((whole, SHORTER[tool] | {"notes": "x"}), ENDED[wire_name])]
    not_answers += [Calls((whole,), reason) for reason in WITHHELD[wire_name]]
    for reply in not_answers:
        wire, request = await _request_of(wire_name, route, [reply, True])
        before, spent = await _stored()
        assert await _post(request) == _refused(route, detail), reply.reason
        assert len(wire.requests) == 1
        after, booked = await _stored()
        assert after == before
        assert booked - spent == 10


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("route", sorted(ROUTES.keys() - {"generate"}))
async def test_a_model_that_repeats_its_call_is_answered(wire_name, route):
    _tool, whole, request, check, _detail = ROUTES[route]
    wire = _route_with(
        wire_name, route, refuses=False, replies=[Calls((whole, whole), ENDED[wire_name])]
    )
    status, body = await _post(request())
    assert status == 200 and check(body), body
    assert len(wire.requests) == 1


@pytest.mark.parametrize("wire_name", sorted(WIRES))
async def test_a_topology_split_into_two_equal_calls_is_not_answered_by_one_half(
    wire_name, monkeypatch
):
    """Four devices, two in each call, and the second call counts its roles from one again:
    one of the two calls would read as a whole topology of two devices, and the lab has the
    devices for it."""

    async def _inventory() -> InventorySummary:
        return InventorySummary({"mock-template": 4}, {"mock-template": "tpl-1"})

    async def _devices(token, template_id, count):
        return [
            {
                "id": f"dev-{n}",
                "name": f"dev-{n}",
                "template_id": template_id,
                "status": "AVAILABLE",
            }
            for n in range(count)
        ]

    monkeypatch.setitem(app.dependency_overrides, _inventory_provider, lambda: _inventory)
    monkeypatch.setattr(generator_module, "fetch_available_devices", _devices)
    device = {"template_name": "mock-template", "topology_type": "PHYSICAL"}
    half = {**PROPOSAL, "devices": [{**device, "role": role} for role in ("server1", "server2")]}
    *_, request, _check, detail = ROUTES["generate"]
    _route_with(wire_name, "generate", refuses=False, replies=[Calls((half,), ENDED[wire_name])])
    status, body = await _post(request())
    assert status == 200 and len(body["devices"]) == 2, "one half alone is a topology"
    wire = _route_with(
        wire_name, "generate", refuses=False, replies=[Calls((half, half), ENDED[wire_name])]
    )
    assert await _post(request()) == (502, {"detail": detail})
    assert len(wire.requests) == 1


@pytest.mark.parametrize("wire_name", sorted(WIRES))
async def test_a_cut_second_attempt_ends_the_run_and_the_stored_draft_stays(wire_name, monkeypatch):
    """The first attempt of the refinement fails validation and the correction is cut: no
    third attempt, both attempts' tokens booked, and not even the first attempt is stored."""
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 10**6)
    attempt = Calls(({**RECIPE, "driver_py": "not a driver"},), ENDED[wire_name])
    cut = Calls((RECIPE,), LIMITS[wire_name][0])
    wire, request = await _request_of(wire_name, "recipe-refine", [attempt, cut, True])
    before, spent = await _stored()
    report = {**GOOD_REPORT, "valid": False, "structural": {"passed": False, "errors": ["no"]}}
    with patch(
        "app.services.recipe_author.validate_with_execution", new=AsyncMock(return_value=report)
    ):
        status, body = await _post(request)
    assert (status, body) == (502, {"detail": CUT_DETAILS["recipe-refine"]})
    assert len(wire.requests) == 2
    after, booked = await _stored()
    assert after == before and after["recipe_drafts"]
    assert booked - spent == 20


# --- A call whose arguments are no JSON object, in a reply that ended by itself -----------

BAD_REPORT = {**GOOD_REPORT, "valid": False, "structural": {"passed": False, "errors": ["no"]}}
# Every word under which the judgment reads a reply as whole.
ENDINGS = {
    "anthropic": ["end_turn", "tool_use", "stop_sequence"],
    "openai": ["stop", "tool_calls", "function_call"],
}
# What the person reads, and how many requests the model got. A call of the plans of devices is
# refused the same way in their own files.
UNREADABLE = {
    "generate": ("AI returned a response that did not match the expected schema", 1),
    "suggest-identity": ("AI returned a malformed suggestion", 1),
    "recipe-draft": (
        "The AI gave no draft that could be read, so no draft was stored. Try again, or ask for "
        "a shorter recipe.",
        3,
    ),
    "recipe-refine": (
        "The AI gave no draft that could be read, so the draft was not changed. Try again, or "
        "ask for a shorter recipe.",
        3,
    ),
    "classify-preview": (NO_USABLE_DISTRIBUTION_DETAIL, 2),
    "classify-internal": (NO_USABLE_DISTRIBUTION_DETAIL, 2),
}


def _validator(*reports: dict):
    return patch(
        "app.services.recipe_author.validate_with_execution", new=AsyncMock(side_effect=reports)
    )


def test_the_sentences_of_an_unreadable_draft_are_the_ones_the_routes_answer():
    assert UNREADABLE["recipe-draft"][0] == RECIPE_DRAFT_UNREADABLE_DETAIL
    assert UNREADABLE["recipe-refine"][0] == RECIPE_REFINE_UNREADABLE_DETAIL


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("route", sorted(UNREADABLE))
async def test_nothing_of_a_call_without_readable_arguments_is_stored(
    wire_name, route, monkeypatch
):
    """Arguments that stop before their end, none, and JSON that is no object, one of them a
    list Python would take for an object."""
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 10**6)
    tool, whole, *_ = ROUTES["recipe-draft" if route == "recipe-refine" else route]
    detail, requests = UNREADABLE[route]
    for reason in ENDINGS[wire_name]:
        for given in (json.dumps(whole)[:-5], "", None, [], [list(whole.items())[0]]):
            replies = [Calls((given,), reason)] * requests
            wire, request = await _request_of(wire_name, route, replies)
            before, spent = await _stored()
            with _validator():  # It is asked about nothing.
                status, body = await _post(request)
            assert (status, body) == _refused(route, detail), (reason, given)
            assert len(wire.requests) == requests
            after, booked = await _stored()
            assert after == before
            assert booked - spent == 10 * requests


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("place", [0, 1, 2])
async def test_a_refinement_with_one_unreadable_attempt_stores_the_last_readable_one(
    wire_name, place, monkeypatch
):
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 10**6)
    end = ENDED[wire_name]
    replies = [
        Calls(({**RECIPE, "driver_py": f"draft {n}", "explanation": f"about {n}"},), end)
        for n in range(3)
    ]
    replies[place] = Calls((json.dumps(RECIPE)[:-5],), end)
    wire, request = await _request_of(wire_name, "recipe-refine", replies)
    _before, spent = await _stored()
    with _validator(*[BAD_REPORT] * 2):
        status, body = await _post(request)
    last = 1 if place == 2 else 2
    assert (status, body["driver_py"], body["explanation"]) == (
        200,
        f"draft {last}",
        f"about {last}",
    )
    assert body["valid"] is False and body["validation"] == BAD_REPORT
    assert body["attempts"] == 4, "one of the first run, and every attempt of this one"
    assert len(wire.requests) == 3
    _after, booked = await _stored()
    assert booked - spent == 30
