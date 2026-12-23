"""Four single reads of another HERD service's body take their documented failure path on
a body they cannot use (issue #2249): the availability read (AI-GEN-19), the batch of
paths (AI-RESOLVE-6), the assistant's seed (AI-CONV-3), and the retention lookup of an
idle conversation (AI-CONV-13).

The space per read is the one of test_tools_peer_answers.py. Every bad body that can hold
text holds MARKER, and no answer or log line may hold it.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from app.config import settings
from app.database import Base, engine
from app.main import app
from app.models.conversation import AssistantConversation
from app.services import (
    availability_client,
    cabling_client,
    conversation_repo,
    reservation_context,
    transcript_retention,
)
from app.services import generator as generator_module
from app.services.ai_client import get_ai_client
from app.services.availability_client import AvailabilityUnavailableError
from app.services.cabling_client import CablingUnavailableError
from app.services.generator import AVAILABILITY_UNAVAILABLE_DETAIL, CABLING_UNAVAILABLE_DETAIL
from app.services.reservation_context import (
    ContextUpstreamUnavailableError,
    ReservationNotFoundError,
)
from herd_common.logging import JSONFormatter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._window_upstream import WindowUpstream
from tests.test_generate import (
    _counting_ai,
    _ExplodingAI,
    _override_inventory,
    _override_resolver,
    _patch_cabling_transport,
    _user_token,
)
from tests.test_tools_peer_answers import MARKER, _bodies, _body, _id

RESERVATION, A, B, OTHER = map(_id, range(1, 5))
_Session = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
def _no_body_text_in_a_log(caplog):
    yield
    formatter = JSONFormatter("ai-orchestrator")
    for record in caplog.get_records("call"):
        text = formatter.format(record)
        assert MARKER not in text
        assert "recursion" not in text and "Expecting value" not in text


@pytest.fixture
async def tables():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    app.dependency_overrides.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _peers(monkeypatch, answers: dict[str, bytes | int]) -> list[str]:
    """Every client answers by the longest path ending `answers` holds; returns the paths
    asked. An int is a status without a body."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        for ending in sorted(answers, key=len, reverse=True):
            if request.url.path.endswith(ending):
                answer = answers[ending]
                if isinstance(answer, int):
                    return httpx.Response(answer)
                return httpx.Response(200, content=answer)
        return httpx.Response(404)

    real = httpx.AsyncClient

    class _Client(real):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("transport", httpx.MockTransport(handler))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return seen


# --- which devices are free (AI-GEN-19) ---------------------------------------------------

START = datetime(2027, 1, 1, tzinfo=UTC)


async def _free(monkeypatch, body: bytes) -> set[str]:
    _peers(monkeypatch, {"/availability": body})
    async with httpx.AsyncClient() as client:
        return await availability_client.free_device_ids(
            client, {}, [A, B], START, START + timedelta(hours=1)
        )


def _verdicts(*pairs) -> dict:
    return {"devices": [{"device_id": device, "free": free} for device, free in pairs]}


async def test_the_free_devices_are_the_ones_answered_free(monkeypatch):
    body = json.dumps(_verdicts((A, True), (B, False))).encode()
    assert await _free(monkeypatch, body) == {A}


BAD_AVAILABILITY = _bodies(
    {"devices": None},
    {"devices": []},
    {"devices": [MARKER, MARKER]},
    _verdicts((A, True)),
    _verdicts((A, True), (A, True)),
    _verdicts((A, True), (B, "yes")),
    _verdicts((A, True), (B, True), (MARKER, True)),
)


@pytest.mark.parametrize("body,reason", BAD_AVAILABILITY)
async def test_an_unusable_availability_is_no_answer(monkeypatch, caplog, body, reason):
    with pytest.raises(AvailabilityUnavailableError) as failed:
        await _free(monkeypatch, _body(body))
    assert (failed.value.error_class, failed.value.status_code) == ("UpstreamBodyUnusable", 200)
    (record,) = [r for r in caplog.records if r.getMessage() == "availability_unavailable"]
    assert record.reason == reason


async def _generate(client: httpx.AsyncClient, form: dict) -> httpx.Response:
    async with client:
        return await client.post(
            "/generate", data=form, headers={"Authorization": f"Bearer {_user_token()}"}
        )


def _app_client() -> httpx.AsyncClient:
    """Built before a fake replaces the transport of every client made after it."""
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


@pytest.mark.parametrize("body,reason", _bodies({"devices": MARKER}))
async def test_generate_answers_the_availability_503(monkeypatch, tables, body, reason):
    """Through the route, before any model call."""
    client = _app_client()
    up = WindowUpstream(templates={"sw": ["AVAILABLE"]})
    up.availability_override = lambda request: httpx.Response(200, content=_body(body))
    up.install(monkeypatch)
    monkeypatch.setattr(settings, "ai_api_key", "sk-ant-fake")
    app.dependency_overrides[get_ai_client] = lambda: _ExplodingAI()
    start = datetime.now(UTC) + timedelta(days=1)
    resp = await _generate(
        client,
        {
            "prompt": "x",
            "start_time": start.isoformat(),
            "end_time": (start + timedelta(hours=1)).isoformat(),
        },
    )
    assert (resp.status_code, resp.json()) == (503, {"detail": AVAILABILITY_UNAVAILABLE_DETAIL})
    assert len(up.availability_requests()) == 1


# --- the paths between candidates (AI-RESOLVE-6) ------------------------------------------


def _result(source: str = A, target: str = B, **changed) -> dict:
    return {
        "source_device_id": source,
        "target_device_id": target,
        "reachable": True,
        "error": None,
        **changed,
    }


BAD_RESULTS = _bodies(
    {"results": None},
    {"results": {MARKER: 1}},
    {"results": []},
    {"results": [MARKER, MARKER]},
    {"results": [_result()]},
    {"results": [_result(), _result(B, A), _result()]},
    {"results": [_result(B, A), _result()]},
    {"results": [_result(), _result(B, OTHER)]},
    {"results": [_result(), _result(B, A, reachable="false")]},
    {"results": [_result(), _result(B, A, reachable=None)]},
    {"results": [_result(), _result(B, A, error=[MARKER])]},
)


async def test_the_paths_are_answered_in_the_order_asked(monkeypatch):
    results = [_result(), _result(B, A, reachable=False, error="Device not found")]
    _peers(monkeypatch, {"/pathfind/batch": json.dumps({"results": results}).encode()})
    assert await cabling_client.fetch_pathfind_batch("t", [(A, B), (B, A)]) == results


@pytest.mark.parametrize("body,reason", BAD_RESULTS)
async def test_an_unusable_batch_of_paths_is_no_answer(monkeypatch, caplog, body, reason):
    """A result that is missing or for another pair never reads as "not reachable"."""
    _peers(monkeypatch, {"/pathfind/batch": _body(body)})
    with pytest.raises(CablingUnavailableError, match="^pathfind returned an unusable body$"):
        await cabling_client.fetch_pathfind_batch("t", [(A, B), (B, A)])
    assert f"pathfind_batch_bad_body: {reason}" in caplog.text


@pytest.mark.parametrize("body,reason", _bodies({"results": MARKER}))
async def test_generate_answers_the_cabling_503(monkeypatch, tables, body, reason):
    """Through the route and the real cabling client: one model call, no repair."""
    monkeypatch.setattr(settings, "ai_api_key", "sk-ant-fake")
    client = _app_client()
    _override_inventory({"EX3400": 8, "Client": 8})
    _override_resolver(monkeypatch)
    monkeypatch.setattr(
        generator_module, "fetch_pathfind_batch", cabling_client.fetch_pathfind_batch
    )
    _patch_cabling_transport(monkeypatch, lambda request: httpx.Response(200, content=_body(body)))
    calls = _counting_ai(
        {
            "purpose": "one link",
            "devices": [
                {"role": "fw", "template_name": "EX3400"},
                {"role": "client", "template_name": "Client"},
            ],
            "edges": [{"source_role": "fw", "target_role": "client", "layer": "L2"}],
        }
    )
    resp = await _generate(client, {"prompt": "x"})
    assert (resp.status_code, resp.json()) == (503, {"detail": CABLING_UNAVAILABLE_DETAIL})
    assert len(calls) == 1


# --- the assistant's seed (AI-CONV-3) -----------------------------------------------------

RESERVATION_ROW = {"id": RESERVATION, "status": "ACTIVE", "device_ids": [A, B]}
BAD_RESERVATIONS = _bodies(
    {**RESERVATION_ROW, "id": OTHER},
    {"status": "ACTIVE", "device_ids": [A]},
    {"id": RESERVATION, "status": "ACTIVE"},
    {**RESERVATION_ROW, "device_ids": None},
    {**RESERVATION_ROW, "device_ids": MARKER},
    {**RESERVATION_ROW, "device_ids": [A, 5]},
    {**RESERVATION_ROW, "device_ids": [MARKER]},
)
BAD_SEED_DEVICES = _bodies({"id": OTHER, "name": MARKER}, {"name": MARKER})
SEED_CASES = [
    pytest.param(peer, *case.values, id=f"{peer}-{case.id}")
    for peer, cases in (("reservations", BAD_RESERVATIONS), ("inventory", BAD_SEED_DEVICES))
    for case in cases
]


def _seed_peers(monkeypatch, peer: str = "", body: bytes | int = b"") -> list[str]:
    answers: dict[str, bytes | int] = {
        f"/{RESERVATION}": json.dumps(RESERVATION_ROW).encode(),
        f"/devices/{A}": json.dumps({"id": A, "name": "sw-a"}).encode(),
        f"/devices/{B}": json.dumps({"id": B, "name": "sw-b"}).encode(),
    }
    if peer:
        answers[f"/{RESERVATION}" if peer == "reservations" else f"/devices/{B}"] = body
    return _peers(monkeypatch, answers)


async def _seed() -> reservation_context.ReservationSeed:
    return await reservation_context.gather_reservation_seed("t", uuid.UUID(RESERVATION))


async def test_the_seed_holds_what_the_two_services_answered(monkeypatch):
    _seed_peers(monkeypatch)
    assert [device["name"] for device in (await _seed()).devices] == ["sw-a", "sw-b"]


async def test_only_a_404_says_a_record_is_not_there(monkeypatch):
    _seed_peers(monkeypatch, "inventory", 404)
    assert [device["name"] for device in (await _seed()).devices] == ["sw-a"]
    _seed_peers(monkeypatch, "reservations", 404)
    with pytest.raises(ReservationNotFoundError):
        await _seed()


@pytest.mark.parametrize("peer,body,reason", SEED_CASES)
async def test_an_unusable_seed_record_is_unavailable_never_not_found(
    monkeypatch, caplog, peer, body, reason
):
    _seed_peers(monkeypatch, peer, _body(body))
    with pytest.raises(ContextUpstreamUnavailableError) as failed:
        await _seed()
    assert (failed.value.service, failed.value.error_class, failed.value.status_code) == (
        peer,
        "UpstreamBodyUnusable",
        200,
    )
    (record,) = [
        r for r in caplog.records if r.getMessage() == "assistant_seed_upstream_unavailable"
    ]
    assert record.reason == reason


@pytest.mark.parametrize("path", ["assistant", "assistant/stream"])
@pytest.mark.parametrize("peer,body,reason", SEED_CASES)
async def test_the_first_turn_answers_the_seeds_503(monkeypatch, tables, path, peer, body, reason):
    """Through both assistant routes: no model is asked and no conversation is stored."""
    client = _app_client()
    monkeypatch.setattr(settings, "ai_api_key", "sk-ant-fake")
    app.dependency_overrides[get_ai_client] = lambda: _ExplodingAI()
    _seed_peers(monkeypatch, peer, _body(body))
    async with client:
        resp = await client.post(
            f"/reservations/{RESERVATION}/{path}",
            json={"question": "what do I have?"},
            headers={"Authorization": f"Bearer {_user_token()}"},
        )
    assert (resp.status_code, resp.json()) == (
        503,
        {"detail": "Could not read the reservation or its devices; retry the request."},
    )
    async with _Session() as db:
        assert (await db.execute(select(AssistantConversation.id))).all() == []


# --- may an idle conversation be deleted (AI-CONV-13) -------------------------------------

ENDED = {"status": "COMPLETED", "purpose_classification_pending": False}
BAD_STATUSES = _bodies(
    {"id": B, "status": None},
    {"id": B, "status": ["COMPLETED"]},
    {"id": B, "status": {MARKER: 1}},
    {"id": B, "status": "COMPLETED"},
    {**ENDED, "id": B, "purpose_classification_pending": 0},
    {**ENDED, "id": B, "purpose_classification_pending": MARKER},
    ENDED,
    {**ENDED, "id": A},
    {**ENDED, "id": 5},
)


@pytest.fixture
def _classifier_reads_transcripts(monkeypatch):
    monkeypatch.setattr(settings, "ai_purpose_classification_enabled", True)
    monkeypatch.setattr(settings, "ai_purpose_include_transcripts", True)
    monkeypatch.setattr(settings, "internal_api_token", "retention-internal-token")


@pytest.mark.parametrize("body,reason", BAD_STATUSES)
async def test_one_unusable_answer_keeps_its_conversation_and_no_other(
    monkeypatch, tables, caplog, _classifier_reads_transcripts, body, reason
):
    """One cycle of the sweep: the conversations the good answers release are deleted."""
    answers = {f"/internal/{i}": json.dumps({**ENDED, "id": i}).encode() for i in (A, OTHER)}
    _peers(monkeypatch, {**answers, f"/internal/{B}": _body(body)})
    async with _Session() as db:
        for reservation in (A, B, OTHER):
            conversation = await conversation_repo.create(
                db, user_id=uuid.uuid4(), reservation_id=uuid.UUID(reservation), seed_block="s"
            )
            conversation.last_used_at = datetime.now(UTC) - timedelta(days=365)
        await db.commit()
        assert await conversation_repo.expire_idle(db) == 2
        kept = (await db.execute(select(AssistantConversation.reservation_id))).scalars().all()
    assert kept == [uuid.UUID(B)]
    (record,) = [
        r for r in caplog.records if r.getMessage() == "conversation_retention_lookup_failed"
    ]
    assert (record.reason, record.body_reason) == ("malformed", reason)


async def test_the_retention_lookup_asks_for_a_known_status(
    monkeypatch, _classifier_reads_transcripts
):
    answer = json.dumps({"id": A, "status": "SOMETHING_NEW"}).encode()
    _peers(monkeypatch, {f"/internal/{A}": answer})
    assert await transcript_retention.reservation_keeps_transcript(uuid.UUID(A)) is True
