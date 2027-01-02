"""What a reply reports as its token counts (issue #2662, AI-PROV-24).

The SDKs build a reply without checking it, so an endpoint's `null` reaches the provider class
as None. Added to a running total it was a TypeError after the model had answered. Every count
passes `reported_count`, so each of the routes here answers as it does for an endpoint that
reports no usage at all.
"""

import logging
import uuid
from types import SimpleNamespace

import anthropic
import openai
import pytest
from app import config as config_module
from app.database import AsyncSessionLocal
from app.models.ai_usage import AIUsage
from app.services.ai_client import AIClient, get_ai_client
from app.services.llm_provider import AIError, Usage, reading_a_reply, reported_count
from app.services.providers.anthropic_provider import _response_from_anthropic
from app.services.providers.openai_provider import _response_from_openai
from sqlalchemy import select

from tests.test_structured_call_route import (
    ROUTES,
    WIRES,
    _configured,  # noqa: F401 (autouse fixture)
    _post,
    app,
    setup_db,  # noqa: F401 (autouse fixture)
)

NO_COUNTS = [None, "12", 1.5, -3, True, [12], {"n": 12}]


@pytest.mark.parametrize("count", NO_COUNTS, ids=repr)
def test_what_is_no_count_is_zero_and_said(count, caplog):
    with caplog.at_level(logging.WARNING):
        assert reported_count(SimpleNamespace(prompt_tokens=count), "prompt_tokens") == 0
    [line] = caplog.records
    assert line.getMessage() == "ai_usage_count_unreadable"
    assert (line.count, line.count_type) == ("prompt_tokens", type(count).__name__)


@pytest.mark.parametrize(
    ("reported", "optional", "read"),
    [
        (SimpleNamespace(prompt_tokens=0), False, 0),
        (SimpleNamespace(prompt_tokens=10**12), False, 10**12),
        # No usage at all, as some endpoints answer, and a cache count where nothing is cached.
        (None, False, 0),
        (SimpleNamespace(prompt_tokens=None), True, 0),
        (SimpleNamespace(), True, 0),
    ],
)
def test_a_count_and_an_endpoint_that_reports_none_are_not_logged(reported, optional, read, caplog):
    with caplog.at_level(logging.WARNING):
        assert reported_count(reported, "prompt_tokens", optional=optional) == read
    assert caplog.records == []


def test_an_error_with_its_own_tokens_keeps_them():
    with pytest.raises(AIError) as caught, reading_a_reply(Usage(input_tokens=5)):
        raise AIError("no choices", usage=Usage(input_tokens=7))
    assert caught.value.usage == Usage(input_tokens=7)


@pytest.mark.parametrize("usage", [Usage(input_tokens=1), Usage(output_tokens=1)])
def test_what_cannot_be_read_carries_what_it_cost_and_none_of_its_text(usage):
    with pytest.raises(AIError) as caught, reading_a_reply(usage):
        raise ValueError("model-text")
    assert caught.value.usage is usage
    assert str(caught.value) == "AI reply could not be read: ValueError"


def _sdk_reply(sdk, counts: dict):
    """What each SDK builds of an endpoint's JSON, unchecked, as it does for a real one."""
    if sdk is openai:
        return openai.types.chat.ChatCompletion.construct(
            choices=[{"finish_reason": "stop", "message": {"content": "x"}}],
            usage={"prompt_tokens": counts["in"], "completion_tokens": counts["out"]},
        )
    return anthropic.types.Message.construct(
        content=[{"type": "text", "text": "x"}],
        stop_reason="end_turn",
        usage={"input_tokens": counts["in"], "output_tokens": counts["out"]},
    )


@pytest.mark.parametrize(
    ("sdk", "read"),
    [(anthropic, _response_from_anthropic), (openai, _response_from_openai)],
    ids=["anthropic", "openai"],
)
@pytest.mark.parametrize(
    ("counts", "expected"),
    [
        ({"in": None, "out": None}, (0, 0)),
        ({"in": None, "out": 5}, (0, 5)),
        ({"in": 5, "out": None}, (5, 0)),
        ({"in": 5, "out": 6}, (5, 6)),
    ],
    ids=["neither", "only-output", "only-input", "both"],
)
def test_a_null_count_of_a_real_sdk_reply_is_zero(sdk, read, counts, expected, caplog):
    """Said once for each count that is none, and never for the cache counts that are not there."""
    with caplog.at_level(logging.WARNING):
        response = read(_sdk_reply(sdk, counts), "m")
    assert len(caplog.records) == list(counts.values()).count(None)
    assert (response.usage.input_tokens, response.usage.output_tokens) == expected
    total = Usage(input_tokens=1)
    total.add(response.usage)
    assert total == Usage(input_tokens=1 + expected[0], output_tokens=expected[1])


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("route", sorted(ROUTES))
async def test_every_route_answers_a_reply_whose_counts_are_null(wire_name, route, monkeypatch):
    """The answer is the one of any reply, after one request, and the estimate of AI-QUOTA-3 is
    booked for it."""
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 1_000_000)
    _tool, tool_input, make_request, check, _failed = ROUTES[route]
    wire = WIRES[wire_name](refuses=False, replies=[True], tool_input=tool_input)
    create = wire._create

    async def uncounted(**kwargs):
        reply = await create(**kwargs)
        reply.usage = SimpleNamespace(**dict.fromkeys(vars(reply.usage)))
        return reply

    wire._create = uncounted
    client = AIClient(provider=wire.provider(), max_tokens=64)
    app.dependency_overrides[get_ai_client] = lambda: client
    status, body = await _post(make_request())
    assert status == 200, body
    assert check(body)
    assert len(wire.requests) == 1
    async with AsyncSessionLocal() as db:
        [row] = (await db.execute(select(AIUsage))).scalars()
    assert isinstance(row.user_id, uuid.UUID)
    assert row.input_tokens == 0
    assert row.output_tokens >= 1
