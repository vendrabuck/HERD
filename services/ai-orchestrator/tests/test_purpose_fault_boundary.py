"""Where the internal purpose route failed: before it asked a model, or after (issue #2662,
AI-PURPOSE-14).

Reservations counts an attempt of the reservation for a 500, since a reply that is lost has cost
tokens that only the attempts bound. So a fault of this service itself is a 500 only once a model
was asked. `BEFORE` puts one at each step from the route's first line to the first model request,
and each asks no model; `AFTER` puts one at each step behind the reply, and each asks one. They
run through the real route, the real gathering of signals, the real AIClient, and both provider
classes on the scripted SDKs of `test_structured_call_route.py`, which count the requests.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import Callable
from types import SimpleNamespace

import pytest
from app import config as config_module
from app.database import AsyncSessionLocal
from app.routes import purpose_classification
from app.services import ai_client, purpose_classifier, purpose_signals, usage_repo
from app.services.ai_client import AIClient, get_ai_client
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_structured_call_route import (
    DISTRIBUTION,
    INTERNAL_BODY,
    ROUTES,
    WIRES,
    Calls,
    _AnthropicWire,
    _configured,  # noqa: F401 (autouse fixture)
    app,
    setup_db,  # noqa: F401 (autouse fixture)
)

# Before `_configured` puts a double in its place.
GATHER = purpose_signals.gather_internal_signals
# Text of an error of the database; none may reach an answer.
DATABASE_TEXT = "db-text-5c1e"


@pytest.fixture(autouse=True)
def _real_gathering(_configured, monkeypatch):  # noqa: F811
    async def no_fork(client, reservation_id):
        return None

    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 1_000_000)
    monkeypatch.setattr(purpose_signals, "gather_internal_signals", GATHER)
    monkeypatch.setattr(purpose_signals, "_fetch_fork_internal", no_fork)


def _lost() -> Exception:
    return OperationalError("SELECT 1", {}, Exception(DATABASE_TEXT))


def _raising(error: Callable[[], Exception]) -> Callable:
    async def step(*args, **kwargs):
        raise error()

    return step


async def _never(*args, **kwargs):
    await asyncio.sleep(3600)


def _commit_fails_at(monkeypatch, nth: int) -> None:
    """The route's nth commit before the model is asked fails; the commits after it work."""
    commit, done = AsyncSession.commit, []

    async def counted(self):
        done.append(self)
        if len(done) == nth:
            raise _lost()
        await commit(self)

    monkeypatch.setattr(AsyncSession, "commit", counted)


async def _no_usage_table(monkeypatch):
    async with AsyncSessionLocal() as db:
        await db.execute(text("DROP TABLE ai_usage"))
        await db.commit()


async def _no_pooled_connection(monkeypatch):
    monkeypatch.setattr(
        usage_repo, "get_today_total", _raising(lambda: PoolTimeoutError(DATABASE_TEXT))
    )


async def _no_server(monkeypatch):
    monkeypatch.setattr(
        usage_repo, "get_today_total", _raising(lambda: ConnectionRefusedError(DATABASE_TEXT))
    )


async def _a_read_that_never_ends(monkeypatch):
    monkeypatch.setattr(purpose_classification, "GATE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(usage_repo, "get_today_total", _never)


async def _a_lost_connection_after_the_quota(monkeypatch):
    _commit_fails_at(monkeypatch, 1)


async def _a_commit_that_never_ends(monkeypatch):
    monkeypatch.setattr(purpose_classification, "GATE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(purpose_classification, "end_read_transaction", _never)


async def _a_lost_connection_before_the_signals(monkeypatch):
    _commit_fails_at(monkeypatch, 2)


async def _a_signal_that_raises(monkeypatch):
    monkeypatch.setattr(
        purpose_signals, "_read_devices_internal", _raising(lambda: RuntimeError(DATABASE_TEXT))
    )


async def _a_rollback_that_fails(monkeypatch):
    """The transcript read fails, which leaves only its signal out, and then the rollback."""
    monkeypatch.setattr(purpose_signals, "_gather_transcripts_block", _raising(_lost))
    monkeypatch.setattr(AsyncSession, "rollback", _raising(_lost))


async def _a_lost_connection_before_the_model(monkeypatch):
    monkeypatch.setattr(config_module.settings, "ai_purpose_include_transcripts", False)
    _commit_fails_at(monkeypatch, 3)


async def _a_tool_that_cannot_be_built(monkeypatch):
    def broken(categories):
        raise TypeError(DATABASE_TEXT)

    monkeypatch.setattr(purpose_classifier, "build_classify_purpose_tool", broken)


BEFORE = [
    _no_usage_table,
    _no_pooled_connection,
    _no_server,
    _a_read_that_never_ends,
    _a_lost_connection_after_the_quota,
    _a_commit_that_never_ends,
    _a_lost_connection_before_the_signals,
    _a_signal_that_raises,
    _a_rollback_that_fails,
    _a_lost_connection_before_the_model,
    _a_tool_that_cannot_be_built,
]


def _ask(wire_name: str, *replies) -> tuple:
    wire = WIRES[wire_name](refuses=False, replies=list(replies), tool_input=DISTRIBUTION)
    client = AIClient(provider=wire.provider(), max_tokens=64)
    app.dependency_overrides[get_ai_client] = lambda: client
    return wire


async def _answer(route: str = "classify-internal") -> tuple[int, str]:
    """The status and the whole body, an error of the application answered as the server does."""
    spec = ROUTES[route][2]()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(spec.pop("url"), **spec)
    return resp.status_code, resp.text


async def _booked() -> int:
    async with AsyncSessionLocal() as db:
        return await usage_repo.get_today_total(db, uuid.UUID(INTERNAL_BODY["user_id"]))


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize("fault", BEFORE, ids=lambda f: f.__name__.strip("_"))
async def test_a_fault_before_the_first_request_has_its_word_and_asks_no_model(
    wire_name, fault, monkeypatch, caplog
):
    wire = _ask(wire_name, True)
    with monkeypatch.context() as broken, caplog.at_level(logging.ERROR):
        await fault(broken)
        status, body = await _answer()
    assert (status, json.loads(body)) == (
        503,
        {
            "detail": "Purpose classification could not be started",
            "reason": "failed_before_asking",
        },
    )
    assert wire.requests == []
    [logged] = [r for r in caplog.records if "before_asking" in r.getMessage()]
    assert logged.getMessage() == "ai_purpose_classification_failed_before_asking"
    assert logged.exc_info is not None


async def test_the_preview_answers_such_a_fault_as_before(monkeypatch):
    wire = _ask("anthropic", True)
    await _no_usage_table(monkeypatch)
    assert await _answer("classify-preview") == (500, "Internal Server Error")
    assert wire.requests == []


async def test_a_transcript_read_that_never_ends_leaves_only_its_signal_out(monkeypatch, caplog):
    monkeypatch.setattr(purpose_signals, "TRANSCRIPT_TIMEOUT_S", 0.05)
    monkeypatch.setattr(purpose_signals, "_gather_transcripts_block", _never)
    wire = _ask("anthropic", True)
    status, body = await _answer()
    assert status == 200
    assert json.loads(body)["signals_used"] == ["purpose_text", "duration_status"]
    assert len(wire.requests) == 1
    assert "purpose_signal_transcripts_fetch_failed: TimeoutError" in caplog.messages


async def test_a_connection_lost_as_the_transcript_read_ends_is_that_reads_failure(
    monkeypatch, caplog
):
    """The read ends its own transaction, within its bound, so nothing is left to end later."""
    _commit_fails_at(monkeypatch, 3)
    wire = _ask("anthropic", True)
    assert (await _answer())[0] == 200
    assert len(wire.requests) == 1
    assert "purpose_signal_transcripts_fetch_failed: OperationalError" in caplog.messages


def test_a_database_that_hangs_leaves_the_model_half_of_the_time_reservations_waits():
    """Reservations waits 30 seconds by default (PURPOSE_CLASSIFY_TIMEOUT_SECONDS). Each of the
    two reads ends at its bound, and giving up a connection that hangs takes 2 seconds more."""
    bounds = (purpose_classification.GATE_TIMEOUT_S, purpose_signals.TRANSCRIPT_TIMEOUT_S)
    assert all(bound > 0 for bound in bounds)
    assert sum(bound + 2 for bound in bounds) <= 15


# --- After the reply ----------------------------------------------------------------


def _ended(wire) -> str:
    return "tool_use" if isinstance(wire, _AnthropicWire) else "tool_calls"


def _reply(wire) -> Calls:
    return Calls((DISTRIBUTION,), _ended(wire))


def _text_that_has_no_bytes(wire) -> Calls:
    """A lone surrogate, which JSON can carry and no answer can."""
    return Calls(({**DISTRIBUTION, "rationale": "a\ud800b"},), _ended(wire))


def _breaks(owner, name: str) -> Callable:
    def apply(monkeypatch):
        def broken(*args, **kwargs):
            raise RuntimeError(DATABASE_TEXT)

        monkeypatch.setattr(owner, name, broken)

    return apply


def _nothing_breaks(monkeypatch) -> None: ...


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize(
    ("reply", "fault", "booked"),
    [
        (_reply, _breaks(ai_client, "whole_reply"), 0),
        (_reply, _breaks(purpose_classifier, "normalize_distribution"), 0),
        (_reply, _breaks(usage_repo, "record_usage"), 0),
        (_reply, _breaks(purpose_classification, "PurposeClassification"), 10),
        (_text_that_has_no_bytes, _nothing_breaks, 10),
    ],
    ids=["the-judgment", "the-scores", "the-booking", "the-answer", "the-text"],
)
async def test_a_fault_after_a_reply_is_a_500_that_asked_once(
    wire_name, reply, fault, booked, monkeypatch
):
    wire = _ask(wire_name)
    wire.replies = [reply(wire)]
    with monkeypatch.context() as broken:
        fault(broken)
        assert await _answer() == (500, "Internal Server Error")
    assert len(wire.requests) == 1
    assert await _booked() == booked


@pytest.mark.parametrize("wire_name", sorted(WIRES))
async def test_tokens_that_cannot_be_booked_do_not_lose_the_classification(wire_name, monkeypatch):
    """AI-QUOTA-9 on this route: the database is lost while the model answers."""
    monkeypatch.setattr(usage_repo, "add_tokens", _raising(_lost))
    wire = _ask(wire_name, True)
    status, body = await _answer()
    assert (status, json.loads(body)["top_category"]) == (200, "qa_regression")
    assert len(wire.requests) == 1


def _whole_message(wire, usage: SimpleNamespace) -> SimpleNamespace:
    """A counted reply whose call has no name or arguments to read."""
    if isinstance(wire, _AnthropicWire):
        call = SimpleNamespace(type="tool_use", id="c")
        return SimpleNamespace(content=[call], usage=usage, stop_reason="tool_use")
    message = SimpleNamespace(content=None, tool_calls=[SimpleNamespace(id="c", function=None)])
    choice = SimpleNamespace(message=message, finish_reason="tool_calls")
    return SimpleNamespace(choices=[choice], usage=usage)


@pytest.mark.parametrize("wire_name", sorted(WIRES))
@pytest.mark.parametrize(
    ("tokens", "word"), [(5, "answer_unusable"), (0, "provider_error"), (None, "provider_error")]
)
async def test_a_reply_that_cannot_be_read_costs_an_attempt_when_it_cost_tokens(
    wire_name, tokens, word
):
    """A gateway's page has the status of an answer too; the count is what tells them apart."""
    wire = _ask(wire_name)
    names = ("input_tokens", "output_tokens", "prompt_tokens", "completion_tokens")
    message = _whole_message(wire, SimpleNamespace(**dict.fromkeys(names, tokens)))

    async def create(**kwargs):
        wire.requests.append(kwargs)
        return message

    wire._create = create
    client = AIClient(provider=wire.provider(), max_tokens=64)
    app.dependency_overrides[get_ai_client] = lambda: client
    status, body = await _answer()
    assert (status, json.loads(body)) == (
        502,
        {"detail": "AI classification failed", "reason": word},
    )
    assert len(wire.requests) == 1
    assert await _booked() == (2 * tokens if tokens else 0)


@pytest.mark.parametrize("wire_name", sorted(WIRES))
async def test_an_answer_that_counted_nothing_still_makes_the_failure_after_it_the_asks_own(
    wire_name,
):
    """An endpoint whose counts are `null` answers with scores nobody can use, and the second
    try fails. A model worked on this ask, so an attempt is counted (RES-PURPOSE-7); read by the
    counts alone, it would be asked for again without end."""
    wire = _ask(wire_name)
    wire.replies = [Calls(({**DISTRIBUTION, "distribution": []},), _ended(wire))]
    create = wire._create

    async def uncounted(**kwargs):
        if not wire.replies:
            wire.requests.append(kwargs)
            raise ConnectionResetError
        reply = await create(**kwargs)
        reply.usage = SimpleNamespace(**dict.fromkeys(vars(reply.usage)))
        return reply

    wire._create = uncounted
    client = AIClient(provider=wire.provider(), max_tokens=64)
    app.dependency_overrides[get_ai_client] = lambda: client
    status, body = await _answer()
    assert (status, json.loads(body)["reason"]) == (502, "answer_unusable")
    assert len(wire.requests) == 2
