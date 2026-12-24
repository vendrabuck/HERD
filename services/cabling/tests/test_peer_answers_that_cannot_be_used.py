"""What cabling does when another service's 200 cannot be used (issue #2256).

Three reads, each with its documented answer:

- a device's groups from inventory: not readable, so neither create goes through
  (TOPO-BOUND-3, TOPO-BOUND-4);
- a topology's reservations: none, so a canvas save goes through (TOPO-EDIT-6);
- the device names of an import: the 503 of the whole import, never "no such device"
  (TOPO-BULK-9).

Nothing of the body reaches an answer or a log line.
"""

import contextlib
import io
import json
import logging
import uuid
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.dependencies import get_current_user_payload, require_admin
from app.main import app
from app.models.connection import Connection
from app.models.topology import Topology
from app.services import device_group_guard, device_resolver, reservation_guard
from herd_common.upstream_body import UpstreamBodyUnusable
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

MARKER = "peer-body-marker-41ce"
ID = "abcdef01-2345-4678-9abc-def012345678"
NUMBER = int("1" * 32)  # a JSON integer whose text `uuid.UUID` reads
USER = {"sub": str(uuid.uuid4()), "username": "viewer", "role": "user"}
ADMIN = {"sub": str(uuid.uuid4()), "username": "admin", "role": "admin"}
TOPOLOGY = uuid.uuid4()
SINGLE_REFUSAL = (
    "Could not verify device-group membership; the connection was not created. Retry the request."
)
BULK_REFUSAL = (
    "Could not verify device-group membership for one or more devices in this batch; "
    "no connections were created. Retry the request."
)


def _nested_past_the_parser() -> bytes:
    """An array nested at twice the first doubled depth `json.loads` refuses here, found
    in the thread the product parses in (docs/specs/TESTING.md, issue #1487)."""
    depth = 1_000
    while depth < 2_048_000:
        try:
            json.loads(b"[" * depth + b"]" * depth)
        except RecursionError:
            return b"[" * (2 * depth) + b"]" * (2 * depth)
        depth *= 2
    raise AssertionError("json.loads parsed every depth tried")


# Body, and the reader's fixed reason. None is the body nested past the parser.
UNREADABLE: dict[str, tuple[object, str]] = {
    "not_json": (f"<html>{MARKER}</html>".encode(), "not_json"),
    "empty": (b"", "not_json"),
    "too_deep": (None, "too_deep"),
    "null": (b"null", "wrong_type"),
    "text": (MARKER, "wrong_type"),
    "empty_text": ("", "wrong_type"),
    "number": (NUMBER, "wrong_type"),
    "true": (b"true", "wrong_type"),
}
GROUPS = {
    **UNREADABLE,
    "empty_object": ({}, "wrong_type"),
    "object": ({"items": [{"id": ID}]}, "wrong_type"),
    "ids_not_objects": ([ID], "wrong_field"),
    "id_missing": ([{"name": MARKER}], "wrong_field"),
    "id_null": ([{"id": None}], "wrong_field"),
    "id_a_number": ([{"id": NUMBER}], "wrong_field"),
    "id_a_small_number": ([{"id": 5}], "wrong_field"),
    "id_true": ([{"id": True}], "wrong_field"),
    "id_a_list": ([{"id": [ID]}], "wrong_field"),
    "id_not_a_uuid": ([{"id": MARKER}], "wrong_field"),
    "id_the_text_false": ([{"id": "false"}], "wrong_field"),
    "id_in_upper_case": ([{"id": ID.upper()}], "wrong_field"),
    "id_without_dashes": ([{"id": ID.replace("-", "")}], "wrong_field"),
    "one_good_one_bad": ([{"id": ID}, {"id": 5}], "wrong_field"),
    "one_bad_one_good": ([{"id": None}, {"id": ID}], "wrong_field"),
}
_HELD = {"id": ID, "topology_id": str(TOPOLOGY), "status": "ACTIVE", "user_id": ID}
RESERVATIONS = {
    **UNREADABLE,
    "empty_object": ({}, "wrong_type"),
    "object": ({"items": [_HELD]}, "wrong_type"),
    "rows_not_objects": ([MARKER], "wrong_field"),
    "one_good_one_bad": ([_HELD, 5], "wrong_field"),
}
NAMES = {
    **UNREADABLE,
    "list": ([{"resolved": {"sw": ID}}], "wrong_type"),
    "resolved_missing": ({"note": MARKER}, "wrong_field"),
    "resolved_null": ({"resolved": None}, "wrong_field"),
    "resolved_an_empty_list": ({"resolved": []}, "wrong_field"),
    "resolved_pairs": ({"resolved": [["sw", ID]]}, "wrong_field"),
    "id_a_number": ({"resolved": {"sw": NUMBER}}, "wrong_field"),
    "id_not_a_uuid": ({"resolved": {"sw": MARKER}}, "wrong_field"),
    "one_good_one_bad": ({"resolved": {"sw": ID, "other": 5}}, "wrong_field"),
}


def _content(body: object) -> bytes:
    if body is None:
        return _nested_past_the_parser()
    return body if isinstance(body, bytes) else json.dumps(body).encode()


@contextlib.contextmanager
def _peer_answers(module, *contents: bytes | int | Exception) -> Iterator[AsyncMock]:
    """The calls `module` makes on a client of its own, answered 200 with `contents` in
    turn, the last one again for every later call; yields the calls. A number among them
    is an answer of that status, and an exception is raised by the call."""
    left = list(contents)

    async def _call(url, **_kwargs):
        content = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(content, Exception):
            raise content
        if isinstance(content, int):
            return httpx.Response(content, request=httpx.Request("GET", url))
        return httpx.Response(200, content=content, request=httpx.Request("GET", url))

    calls = AsyncMock(side_effect=_call)
    client = MagicMock()
    client.return_value.__aenter__ = AsyncMock(return_value=MagicMock(get=calls, post=calls))
    client.return_value.__aexit__ = AsyncMock(return_value=False)
    # The module's own name for httpx: the test's client is not routed through it.
    stand_in = MagicMock(AsyncClient=client, HTTPError=httpx.HTTPError)
    with patch.object(module, "httpx", stand_in):
        yield calls


def _nothing_of_the_body(caplog, *answers: str) -> None:
    logged = caplog.text + repr([vars(r) for r in caplog.records])
    assert MARKER not in logged + "".join(answers)


# The reads ----------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("body", "reason"), GROUPS.values(), ids=GROUPS)
async def test_a_group_list_that_cannot_be_used_is_not_known(body, reason, caplog):
    caplog.set_level(logging.DEBUG)
    device = uuid.uuid4()
    with _peer_answers(device_group_guard, _content(body)):
        with pytest.raises(device_group_guard.DeviceGroupsUnreadableError) as refused:
            await device_group_guard.fetch_device_group_ids(device, "tok")
    assert str(refused.value) == reason
    [line] = [r for r in caplog.records if r.name == "app.services.device_group_guard"]
    assert (line.getMessage(), line.reason, line.device_id, line.exc_info) == (
        "device_group_guard_bad_body",
        reason,
        str(device),
        None,
    )
    _nothing_of_the_body(caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize(("body", "reason"), RESERVATIONS.values(), ids=RESERVATIONS)
async def test_a_reservation_list_that_cannot_be_used_blocks_nothing(body, reason, caplog):
    caplog.set_level(logging.DEBUG)
    with _peer_answers(reservation_guard, _content(body)):
        assert await reservation_guard.find_blocking_reservations(TOPOLOGY) == []
    [line] = [r for r in caplog.records if r.name == "app.services.reservation_guard"]
    assert (line.getMessage(), line.reason, line.topology_id, line.exc_info) == (
        "reservation_guard_bad_body",
        reason,
        str(TOPOLOGY),
        None,
    )
    _nothing_of_the_body(caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [{"status": 5}, {"status": None}, {"topology_id": 5}])
async def test_a_row_without_a_usable_status_or_topology_does_not_hide_another(bad):
    """The lock is not given up for one such row: the others still block."""
    with _peer_answers(reservation_guard, _content([{**_HELD, **bad}, _HELD])):
        assert await reservation_guard.find_blocking_reservations(TOPOLOGY) == [_HELD]


@pytest.mark.asyncio
@pytest.mark.parametrize(("body", "reason"), NAMES.values(), ids=NAMES)
async def test_a_name_answer_that_cannot_be_used_is_raised_with_its_reason(body, reason):
    with _peer_answers(device_resolver, _content(body)):
        with pytest.raises(UpstreamBodyUnusable) as refused:
            await device_resolver.resolve_device_names(["sw", "other"])
    assert refused.value.reason == reason


@pytest.mark.asyncio
async def test_a_null_id_leaves_its_name_unresolved():
    """By decision (TOPO-SHAPE-5): a null reads as an absent name does."""
    with _peer_answers(device_resolver, _content({"resolved": {"sw": None, "other": ID}})):
        assert await device_resolver.resolve_device_names(["sw", "other"]) == {"other": ID}


@pytest.mark.asyncio
async def test_a_later_batch_that_cannot_be_used_gives_no_names_at_all():
    names = [f"n{i:05d}-" + "y" * 240 for i in range(300)]
    batches = device_resolver.name_batches(names)
    assert len(batches) > 1
    first = _content({"resolved": {batches[0][0]: ID}})
    with _peer_answers(device_resolver, first, b"{}") as calls:
        with pytest.raises(UpstreamBodyUnusable):
            await device_resolver.resolve_device_names(names)
    assert calls.await_count == 2


# Through the routes -------------------------------------------------------------------


@pytest.fixture
async def sessions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def client(sessions):
    async def _db():
        async with sessions() as session:
            yield session

    def _as(payload: dict) -> None:
        app.dependency_overrides[get_current_user_payload] = lambda: payload
        app.dependency_overrides[require_admin] = lambda: payload

    def _with_real_tokens() -> None:
        """The app's own reading of the token, for a request that carries `_token`."""
        del app.dependency_overrides[get_current_user_payload]
        del app.dependency_overrides[require_admin]

    app.dependency_overrides[get_db] = _db
    _as(ADMIN)
    # A status the app answers, a 500 included, is what these tests see.
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    headers = {"Authorization": "Bearer token"}
    async with AsyncClient(transport=transport, base_url="http://test", headers=headers) as ac:
        ac.act_as = _as
        ac.with_real_tokens = _with_real_tokens
        yield ac
    app.dependency_overrides.clear()


async def _rows(sessions, column) -> list:
    async with sessions() as session:
        return list((await session.execute(select(column))).scalars())


def _token(role: str) -> dict[str, str]:
    claims = {"sub": str(uuid.uuid4()), "username": "someone", "role": role}
    token = jwt.encode(claims, settings.secret_key, algorithm=settings.algorithm)
    return {"Authorization": f"Bearer {token}"}


def _cable() -> dict:
    return {
        "device_a_id": str(uuid.uuid4()),
        "port_a": "eth0",
        "device_b_id": str(uuid.uuid4()),
        "port_b": "eth1",
        "connection_type": "ethernet",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b for b, _ in GROUPS.values()], ids=GROUPS)
async def test_a_bulk_create_on_such_group_lists_creates_nothing(
    client, sessions, monkeypatch, caplog, body
):
    monkeypatch.setattr(settings, "enforce_device_group_boundaries", True)
    with _peer_answers(device_group_guard, _content(body)):
        resp = await client.post("/connections/bulk", json={"items": [_cable(), _cable()]})
    assert (resp.status_code, resp.json()) == (503, {"detail": BULK_REFUSAL})
    assert await _rows(sessions, Connection.id) == []
    # One line for each of the four devices, by reason, then the batch's own.
    assert [r.getMessage() for r in caplog.records if r.name.startswith("app.")] == [
        *["device_group_guard_bad_body"] * 4,
        "bulk_device_group_boundary_unverifiable",
    ]
    _nothing_of_the_body(caplog, resp.text)


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["device_a", "device_b", "both"])
@pytest.mark.parametrize("body", [b for b, _ in GROUPS.values()], ids=GROUPS)
async def test_a_single_create_on_such_group_lists_creates_nothing(
    client, sessions, monkeypatch, caplog, body, which
):
    monkeypatch.setattr(settings, "enforce_device_group_boundaries", True)
    client.with_real_tokens()
    honest = _content([{"id": ID}])
    unusable = _content(body)
    answers = {
        "device_a": [unusable, honest],
        "device_b": [honest, unusable],
        "both": [unusable],
    }[which]
    with _peer_answers(device_group_guard, *answers):
        resp = await client.post("/connections", json=_cable(), headers=_token("admin"))
    assert (resp.status_code, resp.json()) == (503, {"detail": SINGLE_REFUSAL})
    assert await _rows(sessions, Connection.id) == []
    _nothing_of_the_body(caplog, resp.text)


FAILED_CALLS = {
    "unreachable": httpx.ConnectError("no route"),
    "timeout": httpx.ReadTimeout("too slow"),
    "error_500": 500,
    "error_503": 503,
    "error_403": 403,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILED_CALLS.values(), ids=FAILED_CALLS)
async def test_a_single_create_after_a_failed_call_goes_through_and_is_logged(
    client, sessions, monkeypatch, caplog, failure
):
    """TOPO-BOUND-3, by decision (issue #392): a failed call does not block an admin."""
    monkeypatch.setattr(settings, "enforce_device_group_boundaries", True)
    client.with_real_tokens()
    with _peer_answers(device_group_guard, failure):
        resp = await client.post("/connections", json=_cable(), headers=_token("admin"))
    assert resp.status_code == 201, resp.text
    assert [str(i) for i in await _rows(sessions, Connection.id)] == [resp.json()["id"]]
    assert "device_group_boundary_unverified" in [r.getMessage() for r in caplog.records]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILED_CALLS.values(), ids=FAILED_CALLS)
async def test_a_single_create_beside_a_failed_call_is_still_the_503(
    client, sessions, monkeypatch, failure
):
    """Device A's call failed and device B's groups came in a body that cannot be used."""
    monkeypatch.setattr(settings, "enforce_device_group_boundaries", True)
    client.with_real_tokens()
    with _peer_answers(device_group_guard, failure, b"{}"):
        resp = await client.post("/connections", json=_cable(), headers=_token("admin"))
    assert (resp.status_code, resp.json()) == (503, {"detail": SINGLE_REFUSAL})
    assert await _rows(sessions, Connection.id) == []


@pytest.mark.asyncio
async def test_usable_group_lists_still_decide_both_creates(client, sessions, monkeypatch):
    """The control: two groups that differ refuse, a shared one and an empty list, which
    is no group, create; and only an admin's token creates at all."""
    monkeypatch.setattr(settings, "enforce_device_group_boundaries", True)
    client.with_real_tokens()
    admin = _token("admin")
    own, other = _content([{"id": ID}]), _content([{"id": str(uuid.uuid4())}])
    with _peer_answers(device_group_guard, own, other):
        resp = await client.post("/connections", json=_cable(), headers=admin)
    assert resp.status_code == 422
    assert "share none" in resp.json()["detail"]
    with _peer_answers(device_group_guard, own):
        resp = await client.post("/connections", json=_cable(), headers=_token("user"))
    assert resp.status_code == 403
    assert await _rows(sessions, Connection.id) == []
    for answers in ([own, own], [b"[]"], [b"[]", own], [own, b"[]"]):
        with _peer_answers(device_group_guard, *answers):
            resp = await client.post("/connections", json=_cable(), headers=admin)
        assert resp.status_code == 201, resp.text
    with _peer_answers(device_group_guard, b"[]"):
        resp = await client.post("/connections/bulk", json={"items": [_cable()]}, headers=admin)
    assert (resp.status_code, resp.json()["created"]) == (200, 1)
    assert len(await _rows(sessions, Connection.id)) == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b for b, _ in RESERVATIONS.values()], ids=RESERVATIONS)
async def test_a_canvas_save_on_such_a_reservation_list_goes_through(client, caplog, body):
    client.act_as(USER)
    created = (await client.post("/topologies", json={"name": "Lab"})).json()
    with _peer_answers(reservation_guard, _content(body)):
        resp = await client.put(
            f"/topologies/{created['id']}", json={"canvas_data": {"nodes": [{"id": "x"}]}}
        )
    assert resp.status_code == 200, resp.text
    _nothing_of_the_body(caplog, resp.text)


@pytest.mark.asyncio
async def test_a_usable_reservation_list_still_blocks_a_canvas_save(client):
    """The control: another user's live reservation on the topology is the 409."""
    client.act_as(USER)
    created = (await client.post("/topologies", json={"name": "Lab"})).json()
    held = _content([{**_HELD, "topology_id": created["id"]}])
    with _peer_answers(reservation_guard, held):
        resp = await client.put(
            f"/topologies/{created['id']}", json={"canvas_data": {"nodes": [{"id": "x"}]}}
        )
    assert resp.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize(("body", "reason"), NAMES.values(), ids=NAMES)
async def test_an_import_on_such_a_name_answer_is_the_503(client, sessions, caplog, body, reason):
    """No row is reported as naming a device that does not exist, and nothing is stored,
    the row that names no device included."""
    device = {"id": "n1", "data": {"device": {"name": "sw"}}}
    raw = json.dumps([{"name": "a", "canvas": {"nodes": [device]}}, {"name": "b"}]).encode()
    with _peer_answers(device_resolver, _content(body)):
        resp = await client.post(
            "/topologies/import",
            params={"format": "json"},
            files={"file": ("t.json", io.BytesIO(raw), "application/json")},
        )
    assert (resp.status_code, resp.json()) == (
        503,
        {
            "detail": "Could not resolve device names; the import was not processed. "
            "Retry the request."
        },
    )
    assert await _rows(sessions, Topology.name) == []
    assert [r.getMessage() for r in caplog.records if r.name == "app.services.bulk_service"] == [
        f"import_device_name_resolve_unusable reason={reason}"
    ]
    _nothing_of_the_body(caplog, resp.text)
