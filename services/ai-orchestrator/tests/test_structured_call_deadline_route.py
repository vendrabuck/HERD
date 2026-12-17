"""Issue #2034, functional: the four structured routes on a model endpoint that stops
answering (AI-PROV-22, AI-GEN-22).

Each route runs through the service's test client with the real AIClient and the real
provider classes, whose SDK client is a scripted stand-in (the harness of
test_structured_call_route.py). A "stalled" stand-in records the request and never
answers, so only HERD's own bounds can end it: the provider's `timeout_s`
(AI_STRUCTURED_CALL_TIMEOUT_S) or the client's deadline (AI_STRUCTURED_DEADLINE_S),
both set to a fraction of a second here.

POST /generate answers 504 with its fixed text; every other route keeps its existing
answer to a failed model call, the 502 with its fixed text. No route makes a model
request after the one that ran out, and no test waits more than about two seconds.
"""

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from app import config as config_module
from app.database import AsyncSessionLocal
from app.main import app
from app.services import usage_repo
from app.services.ai_client import AIClient, get_ai_client
from app.services.generator import AI_TIMED_OUT_DETAIL

from tests.test_structured_call_route import (  # noqa: F401 (the autouse fixtures)
    ROUTES,
    WIRES,
    _configured,
    _post,
    setup_db,
)

# Wall-clock slack over a bound for "the route answered at the bound", generous so a
# run pinned to one slow core (`taskset -c 0`) still passes.
SLACK_S = 2.0

# The answer each route gives a model request that ran out of time.
TIMED_OUT = {
    "generate": (504, AI_TIMED_OUT_DETAIL),
    "suggest-identity": (502, "AI suggestion failed"),
    "recipe-draft": (502, "AI recipe drafting failed"),
    "classify-preview": (502, "AI classification failed"),
    "classify-internal": (502, "AI classification failed"),
}


def _wire(wire_name: str, route: str, *, delay_s: float | None, tool_input=None):
    """A route whose model is the scripted SDK of `wire_name`, delayed: each request is
    recorded in `wire.sent` as it is sent, then waits `delay_s` before its answer (a
    call of the route's tool), or forever when `delay_s` is None."""
    _tool, route_input, *_ = ROUTES[route]
    wire = WIRES[wire_name](
        refuses=False, replies=[True, True, True], tool_input=tool_input or route_input
    )
    answer = wire._create
    wire.sent = []

    async def delayed(**kwargs):
        wire.sent.append(kwargs)
        if delay_s is None:
            await asyncio.Event().wait()
        await asyncio.sleep(delay_s)
        return await answer(**kwargs)

    wire._create = delayed
    provider = wire.provider()
    app.dependency_overrides[get_ai_client] = lambda: AIClient(provider=provider, max_tokens=64)
    return wire


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("route", sorted(ROUTES))
async def test_a_stalled_model_ends_at_the_per_request_timeout(wire_name, route, monkeypatch):
    monkeypatch.setattr(config_module.settings, "ai_structured_call_timeout_s", 0.05)
    monkeypatch.setattr(config_module.settings, "ai_structured_deadline_s", 600.0)
    request = ROUTES[route][2]
    wire = _wire(wire_name, route, delay_s=None)

    started = time.monotonic()
    # Bounded here too, so a broken bound fails the test instead of hanging it.
    status, body = await asyncio.wait_for(_post(request()), SLACK_S + 1)
    elapsed = time.monotonic() - started

    assert (status, body["detail"]) == TIMED_OUT[route]
    assert elapsed < 0.05 + SLACK_S
    assert len(wire.sent) == 1


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("route", sorted(ROUTES))
async def test_a_stalled_model_ends_at_the_deadline(wire_name, route, monkeypatch):
    monkeypatch.setattr(config_module.settings, "ai_structured_call_timeout_s", 300.0)
    monkeypatch.setattr(config_module.settings, "ai_structured_deadline_s", 0.05)
    request = ROUTES[route][2]
    wire = _wire(wire_name, route, delay_s=None)

    started = time.monotonic()
    # Bounded here too, so a broken bound fails the test instead of hanging it.
    status, body = await asyncio.wait_for(_post(request()), SLACK_S + 1)
    elapsed = time.monotonic() - started

    assert (status, body["detail"]) == TIMED_OUT[route]
    assert elapsed < 0.05 + SLACK_S
    assert len(wire.sent) == 1


BAD_PROPOSAL = {
    "purpose": "p",
    "devices": [{"role": "r1", "template_name": "not-in-inventory"}],
    "edges": [],
}


@pytest.mark.parametrize("wire_name", sorted(WIRES))
async def test_generate_stops_its_repair_rounds_at_the_deadline(wire_name, monkeypatch):
    """Every attempt answers a repairable mistake after 0.5 seconds. With a deadline
    of 0.8 seconds the second attempt is cut off at it, the route answers its 504, the
    third attempt (AI_GENERATE_MAX_REPAIRS 2) is never sent, and the first attempt's
    tokens are metered."""
    settings = config_module.settings
    monkeypatch.setattr(settings, "ai_structured_call_timeout_s", 300.0)
    monkeypatch.setattr(settings, "ai_structured_deadline_s", 0.8)
    monkeypatch.setattr(settings, "ai_generate_max_repairs", 2)
    monkeypatch.setattr(settings, "ai_daily_token_quota", 1000)
    wire = _wire(wire_name, "generate", delay_s=0.5, tool_input=BAD_PROPOSAL)
    user_id = uuid.uuid4()
    token = jwt.encode(
        {
            "sub": str(user_id),
            "role": "user",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        },
        settings.secret_key,
        algorithm=settings.algorithm,
    )

    started = time.monotonic()
    status, body = await _post(
        {
            "url": "/generate",
            "data": {"prompt": "a lab"},
            "headers": {"Authorization": f"Bearer {token}"},
        }
    )
    elapsed = time.monotonic() - started

    assert (status, body["detail"]) == (504, AI_TIMED_OUT_DETAIL)
    assert elapsed < 0.8 + SLACK_S
    # Two requests reached the SDK stand-in; the second was cut off at the deadline.
    assert len(wire.sent) == 2
    async with AsyncSessionLocal() as db:
        # The first attempt's answer reported 5 input and 5 output tokens.
        assert await usage_repo.get_today_total(db, user_id) == 10


@pytest.mark.parametrize("wire_name", sorted(WIRES))
async def test_a_refusing_model_whose_retry_stalls_still_meters_the_first_auto_reply(
    wire_name, monkeypatch
):
    """The model refuses the forced tool choice (no tokens reported), answers the first
    request under auto in prose (5 input and 5 output tokens, no tool call), and the
    retry stalls and is cut at the per-request timeout. The route answers its 504 and
    meters the 10 tokens the prose reply spent (AI-GEN-22, AI-QUOTA-5): they reach it
    only through the tokens the structured call attaches to the error."""
    settings = config_module.settings
    monkeypatch.setattr(settings, "ai_structured_call_timeout_s", 0.05)
    monkeypatch.setattr(settings, "ai_structured_deadline_s", 600.0)
    monkeypatch.setattr(settings, "ai_daily_token_quota", 1000)
    _tool, route_input, *_ = ROUTES["generate"]
    wire = WIRES[wire_name](refuses=True, replies=[False], tool_input=route_input)
    answer = wire._create
    sent = []

    async def create(**kwargs):
        sent.append(kwargs)
        if len(sent) == 3:
            await asyncio.Event().wait()
        return await answer(**kwargs)

    wire._create = create
    provider = wire.provider()
    app.dependency_overrides[get_ai_client] = lambda: AIClient(provider=provider, max_tokens=64)
    user_id = uuid.uuid4()
    token = jwt.encode(
        {
            "sub": str(user_id),
            "role": "user",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        },
        settings.secret_key,
        algorithm=settings.algorithm,
    )

    status, body = await asyncio.wait_for(
        _post(
            {
                "url": "/generate",
                "data": {"prompt": "a lab"},
                "headers": {"Authorization": f"Bearer {token}"},
            }
        ),
        SLACK_S + 1,
    )

    assert (status, body["detail"]) == (504, AI_TIMED_OUT_DETAIL)
    # The refused forced request, the prose answer under auto, and the stalled retry.
    assert len(sent) == 3
    async with AsyncSessionLocal() as db:
        assert await usage_repo.get_today_total(db, user_id) == 10
