"""Every refusal the internal purpose route can give, and the fixed word that says whose it is
(issue #2648, AI-PURPOSE-14).

One table, `REFUSALS`, run through the real route, the real AIClient, and both real provider
classes on the scripted SDKs of `test_structured_call_route.py`. Each row says what the
provider did and what the route answers: the status and `detail` it always had, and `reason`.
The preview answers the same status and `detail` and no `reason`.

The rule the words follow, held for every row: the tokens of an ask are booked exactly when
its word says that the model answered (`answer_unusable`, `answer_cut`). So an ask that spent
something is always the reservation's own, which bounds what one reservation can spend.
"""

import ast
import asyncio
import inspect
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace

import httpx2
import pytest
from app import config as config_module
from app.database import AsyncSessionLocal
from app.routes import purpose_classification
from app.routes.purpose_classification import (
    AI_CLASSIFICATION_CUT_DETAIL,
    AI_CLASSIFICATION_FAILED_DETAIL,
)
from app.services import usage_repo
from app.services.ai_client import (
    AI_NOT_CONFIGURED_DETAIL,
    AI_PROVIDER_UNREACHABLE_DETAIL,
    AIClient,
    get_ai_client,
)
from app.services.llm_provider import Usage
from app.services.purpose_classifier import NO_USABLE_DISTRIBUTION_DETAIL
from herd_common.purpose_refusal import PurposeRefusal

from tests.test_structured_call_route import (
    CUT,
    INTERNAL_BODY,
    ROUTES,
    WIRES,
    Calls,
    _AnthropicWire,
    _configured,  # noqa: F401 (autouse fixture)
    _post,
    app,
    setup_db,  # noqa: F401 (autouse fixture)
)

# Words the model's own text carries in these replies; none may reach an answer.
MODEL_TEXT = "Here is my answer in prose."
HANG = "hang"


def _status_error(status: int) -> Callable:
    """The provider's SDK error for an HTTP `status`, with text of its own in the body."""

    def make(wire):
        names = {
            400: "BadRequestError",
            401: "AuthenticationError",
            403: "PermissionDeniedError",
            404: "NotFoundError",
            413: "APIStatusError",
            422: "UnprocessableEntityError",
            429: "RateLimitError",
        }
        body = {"error": {"message": "provider-text-7f3a"}}
        response = httpx2.Response(
            status, json=body, request=httpx2.Request("POST", "http://wire.test/v1")
        )
        cls = getattr(wire.sdk, names.get(status, "InternalServerError"))
        return cls("provider-text-7f3a", response=response, body=body)

    return make


def _unreachable(wire):
    return wire.sdk.APIConnectionError(request=httpx2.Request("POST", "http://wire.test/v1"))


def _unusable(wire) -> Calls:
    return Calls(({"distribution": [], "rationale": MODEL_TEXT},), _ended(wire))


def _ended(wire) -> str:
    return "tool_use" if isinstance(wire, _AnthropicWire) else "tool_calls"


def _withheld(wire) -> str:
    return "refusal" if isinstance(wire, _AnthropicWire) else "content_filter"


def _call_of(given: dict) -> Callable:
    return lambda wire: Calls((given,), _ended(wire))


def _two_that_differ(wire) -> Calls:
    one, other = (
        {"distribution": [{"category": c, "probability": 1.0}], "rationale": "r"}
        for c in ("other", "qa_regression")
    )
    return Calls((one, other), _ended(wire))


def _empty_reply(*, counted: bool, zero: bool = False) -> Callable:
    """A 200 that holds nothing at all, with a count of tokens, a count of zero, or none."""

    def make(wire):
        if isinstance(wire, _AnthropicWire):
            if not counted:
                return _status_error(500)(wire)
            usage = SimpleNamespace(input_tokens=5, output_tokens=0)
            return SimpleNamespace(content=[], usage=usage, stop_reason="end_turn")
        usage = None
        if counted or zero:
            usage = SimpleNamespace(prompt_tokens=0 if zero else 5, completion_tokens=0)
        return SimpleNamespace(choices=[], usage=usage)

    return make


@dataclass(frozen=True)
class Refusal:
    id: str
    replies: list
    status: int
    detail: str
    reason: str
    # Answers a forced tool choice with a 400 first, so the structured call asks under auto.
    refuses_forced: bool = False


FAILED, UNREACHABLE = AI_CLASSIFICATION_FAILED_DETAIL, AI_PROVIDER_UNREACHABLE_DETAIL
NO_DISTRIBUTION = NO_USABLE_DISTRIBUTION_DETAIL

REFUSALS = [
    # The model answered, and the answer cannot be used.
    Refusal(
        "no-usable-distribution",
        [_unusable, _unusable],
        502,
        NO_DISTRIBUTION,
        "answer_unusable",
    ),
    *[
        Refusal(
            f"a-{name}-for-a-{field}",
            [_call_of({"distribution": [{**entry, field: value}]})] * 2,
            502,
            NO_DISTRIBUTION,
            "answer_unusable",
        )
        for entry in ({"category": "other", "probability": 1.0},)
        for field, name, value in (
            ("category", "list", ["other"]),
            ("probability", "number-past-a-float", 10**400),
        )
    ],
    Refusal("no-call", [False], 502, FAILED, "answer_unusable"),
    Refusal(
        "no-call-twice-under-auto",
        [False, False],
        502,
        FAILED,
        "answer_unusable",
        refuses_forced=True,
    ),
    Refusal("two-calls-that-differ", [_two_that_differ], 502, FAILED, "answer_unusable"),
    Refusal(
        "a-call-the-provider-withholds",
        [lambda wire: Calls((ROUTES["classify-internal"][1],), _withheld(wire))],
        502,
        FAILED,
        "answer_unusable",
    ),
    Refusal(
        "text-the-provider-withholds",
        [lambda wire: Calls((), _withheld(wire))],
        502,
        FAILED,
        "answer_unusable",
    ),
    Refusal("nothing-but-counted", [_empty_reply(counted=True)], 502, FAILED, "answer_unusable"),
    Refusal("cut-in-text", [CUT], 502, AI_CLASSIFICATION_CUT_DETAIL, "answer_cut"),
    Refusal(
        "cut-on-the-retry",
        [_unusable, CUT],
        502,
        AI_CLASSIFICATION_CUT_DETAIL,
        "answer_cut",
    ),
    # It answered, and the retry did not reach it: the spent request is still this ask's.
    Refusal(
        "unusable-then-rate-limited",
        [_unusable, _status_error(429)],
        502,
        FAILED,
        "answer_unusable",
    ),
    Refusal(
        "unusable-then-unreachable",
        [_unusable, _unreachable],
        503,
        UNREACHABLE,
        "answer_unusable",
    ),
    Refusal("unusable-then-too-slow", [_unusable, HANG], 502, FAILED, "answer_unusable"),
    Refusal(
        "no-call-then-rate-limited-under-auto",
        [False, _status_error(429)],
        502,
        FAILED,
        "answer_unusable",
        refuses_forced=True,
    ),
    # Its request ran out of time.
    Refusal("too-slow", [HANG], 502, FAILED, "model_timeout"),
    # Nothing could be asked.
    *[
        Refusal(
            f"provider-answers-{status}", [_status_error(status)] * 2, 502, FAILED, "provider_error"
        )
        for status in (401, 403, 404, 429, 500, 503, 529)
    ],
    # The provider refused the request itself: as the forced choice and under auto for a 400 and
    # a 422, which the structured call asks again, once for a 413.
    *[
        Refusal(
            f"provider-answers-{status}",
            [_status_error(status)] * 2,
            502,
            FAILED,
            "request_refused",
        )
        for status in (400, 413, 422)
    ],
    Refusal(
        "too-large-under-auto",
        [_status_error(413)],
        502,
        FAILED,
        "request_refused",
        refuses_forced=True,
    ),
    Refusal(
        "a-wrong-key-after-a-refused-choice",
        [_status_error(401)],
        502,
        FAILED,
        "provider_error",
        refuses_forced=True,
    ),
    Refusal(
        "unusable-then-refused",
        [_unusable, _status_error(413)],
        502,
        FAILED,
        "answer_unusable",
    ),
    Refusal(
        "nothing-and-not-counted", [_empty_reply(counted=False)], 502, FAILED, "provider_error"
    ),
    Refusal(
        "rate-limited-under-auto",
        [_status_error(429)],
        502,
        FAILED,
        "provider_error",
        refuses_forced=True,
    ),
    Refusal("unreachable", [_unreachable], 503, UNREACHABLE, "provider_unreachable"),
]

ANSWERED = {"answer_unusable", "answer_cut"}


def _wire(name: str, refusal: Refusal):
    """The scripted SDK, whose replies may also be made from the wire: an error the SDK raises,
    a whole SDK message, or none at all (HANG)."""

    class Wire(WIRES[name]):
        def take(self, kwargs, forced):
            reply = super().take(kwargs, forced)
            if isinstance(reply, Exception):
                raise reply
            return reply

        async def _create(self, **kwargs):
            if callable(self.replies[0]):
                self.replies[0] = self.replies[0](self)
            if self.replies[0] == HANG:
                self.take(kwargs, False)
                await asyncio.sleep(3600)
            if isinstance(self.replies[0], SimpleNamespace):
                return self.take(kwargs, False)
            return await super()._create(**kwargs)

    return Wire(refuses=refusal.refuses_forced, replies=refusal.replies, tool_input={})


async def _booked(user_id: str) -> int:
    async with AsyncSessionLocal() as db:
        return await usage_repo.get_today_total(db, uuid.UUID(user_id))


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("refusal", REFUSALS, ids=[r.id for r in REFUSALS])
async def test_every_refusal_says_whose_it_is(wire_name, refusal, monkeypatch):
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 1_000_000)
    for route in ("classify-internal", "classify-preview"):
        wire = _wire(wire_name, refusal)
        provider = wire.provider()
        app.dependency_overrides[get_ai_client] = lambda provider=provider: AIClient(
            provider=provider, max_tokens=64, structured_call_timeout_s=0.05
        )
        status, body = await _post(ROUTES[route][2]())
        expected = {"detail": refusal.detail}
        if route == "classify-internal":
            expected["reason"] = refusal.reason
            booked = await _booked(INTERNAL_BODY["user_id"])
            assert (booked > 0) == (refusal.reason in ANSWERED), booked
        assert (status, body) == (refusal.status, expected), route
        assert len(wire.requests) <= 2 + refusal.refuses_forced


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize(("name", "tokens"), [("no-call", 10), ("cut-on-the-retry", 20)])
async def test_a_refusal_books_every_request_that_was_answered(
    wire_name, name, tokens, monkeypatch
):
    """Each answered request of the scripted SDKs reports ten tokens."""
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 1_000_000)
    [refusal] = [r for r in REFUSALS if r.id == name]
    client = AIClient(provider=_wire(wire_name, refusal).provider(), max_tokens=64)
    app.dependency_overrides[get_ai_client] = lambda: client
    await _post(ROUTES["classify-internal"][2]())
    assert await _booked(INTERNAL_BODY["user_id"]) == tokens


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("refuses_forced", [False, True])
async def test_the_most_one_ask_can_spend(wire_name, refuses_forced, monkeypatch):
    """RES-PURPOSE-7's bound. Every reply that leads to another request, one after the other:
    two answered requests, and four where a forced choice is refused, since each of the
    classifier's two tries then gets one reminder (AI-PROV-21)."""
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 1_000_000)
    each_try = [False, _unusable] if refuses_forced else [_unusable]
    asked = Refusal(
        "the-most",
        each_try * 2 + [_unusable],
        502,
        NO_DISTRIBUTION,
        "answer_unusable",
        refuses_forced,
    )
    wire = _wire(wire_name, asked)
    client = AIClient(provider=wire.provider(), max_tokens=64)
    app.dependency_overrides[get_ai_client] = lambda: client
    status, body = await _post(ROUTES["classify-internal"][2]())
    assert (status, body["reason"]) == (502, "answer_unusable")
    assert len(wire.requests) == len(each_try) * 2 + refuses_forced
    assert await _booked(INTERNAL_BODY["user_id"]) == 10 * len(each_try) * 2


async def test_the_owners_quota_is_the_owners(monkeypatch):
    """The refusal comes before any model is asked, so it spends nothing."""
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 100)
    wire = _wire("anthropic", REFUSALS[0])
    client = AIClient(provider=wire.provider(), max_tokens=64)
    app.dependency_overrides[get_ai_client] = lambda: client
    async with AsyncSessionLocal() as db:
        await usage_repo.record_usage(
            db, uuid.UUID(INTERNAL_BODY["user_id"]), Usage(input_tokens=150)
        )
    status, body = await _post(ROUTES["classify-internal"][2]())
    assert status == 429
    assert body.keys() == {"detail", "reason"}
    assert body["detail"].keys() == {"limit", "used", "remaining", "reset_at"}
    assert body["reason"] == "owner_quota"
    assert wire.requests == []
    assert await _booked(INTERNAL_BODY["user_id"]) == 150


async def test_no_provider_is_configured(monkeypatch):
    monkeypatch.setattr(config_module.settings, "ai_api_key", "")
    monkeypatch.setattr(config_module.settings, "ai_base_url", "")
    assert await _post(ROUTES["classify-internal"][2]()) == (
        503,
        {"detail": AI_NOT_CONFIGURED_DETAIL, "reason": "not_configured"},
    )


def test_the_table_holds_every_word():
    asked = {r.reason for r in REFUSALS}
    others = {"owner_quota", "not_configured", "failed_before_asking"}
    assert asked | others == set(PurposeRefusal)


def test_no_refusal_of_the_route_goes_out_without_its_word():
    """Read from the route's own code: the only plain HTTPExceptions are its two 403s, whose
    readers tell them apart by the detail (AI-PURPOSE-1, AI-PURPOSE-2)."""
    tree = ast.parse(inspect.getsource(purpose_classification))
    plain = [
        ast.unparse(node.args[0])
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "HTTPException"
    ]
    assert plain == ["status.HTTP_403_FORBIDDEN"] * 2
