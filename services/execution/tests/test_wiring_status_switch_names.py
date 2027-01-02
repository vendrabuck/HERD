"""The switch name on every wiring status row (issue #2139, WIRE-STATUS-11, WIRE-STATUS-12).

Two parts. The fetcher `device_names.fetch_device_names` is tested on its own, against a
stand-in inventory (`internal_client_lifespan(transport=httpx.MockTransport(...))`):
what it asks, what it answers, and every way it fails open. The route
`GET /internal/reservations/{id}/wiring-status` is then tested through its real surface
with the real fetcher put back in place of the suite's autouse stand-in
(`_inventory_names_no_switch` in `services/execution/conftest.py`), over all three
layers: a name on every row of a switch inventory answers for, null for a switch it no
longer holds, null on every row when inventory does not answer or answers something
unusable, and still a 200 with every other field as before.
"""

import asyncio
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from app.database import Base, get_db
from app.main import app
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.route_assignment import RouteAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import device_names

# The real fetcher, imported before the autouse fixture replaces the module's name.
from app.services.device_names import fetch_device_names
from app.services.wiring_settle import SETTLE_MODELS
from herd_common.internal_client import internal_client_lifespan
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)

RES_ID = uuid.uuid4()
TOKEN_HEADER = {"X-Internal-Token": "test-token"}
SWITCH_A = uuid.uuid4()
SWITCH_B = uuid.uuid4()
NAME_A = "core-sw-01"
NAME_B = "edge-sw-07"
# Text no log line or response may carry: it stands for whatever inventory's body held.
BODY_SENTINEL = "inventory-body-text-never-logged"


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _override_get_db() -> AsyncSession:
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
def real_names(monkeypatch):
    """Put the real fetcher back where the route looks it up."""
    monkeypatch.setattr(device_names, "fetch_device_names", fetch_device_names)


class Inventory:
    """A stand-in for inventory's `POST /internal/devices/batch`."""

    def __init__(self, names: dict[uuid.UUID, str] | None = None, answer=None):
        self.names = names or {}
        # A callable (request) to httpx.Response that replaces the honest answer.
        self.answer = answer
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.answer is not None:
            return self.answer(request)
        asked = json.loads(request.content)["device_ids"]
        return httpx.Response(
            200,
            json=[
                {"id": d, "name": self.names[uuid.UUID(d)], "connection_type": None, "status": "x"}
                for d in asked
                if uuid.UUID(d) in self.names
            ],
        )

    def lifespan(self):
        return internal_client_lifespan(transport=httpx.MockTransport(self.handler))

    def asked(self) -> list[list[str]]:
        return [json.loads(r.content)["device_ids"] for r in self.requests]


# --- The fetcher ------------------------------------------------------------


async def test_no_ids_asks_nothing():
    inventory = Inventory({SWITCH_A: NAME_A})
    async with inventory.lifespan():
        assert await fetch_device_names([]) == {}
    assert inventory.requests == []


async def test_names_come_from_one_internal_batch_read_of_the_distinct_ids():
    inventory = Inventory({SWITCH_A: NAME_A, SWITCH_B: NAME_B})
    async with inventory.lifespan():
        names = await fetch_device_names([SWITCH_A, SWITCH_B, SWITCH_A])
    assert names == {SWITCH_A: NAME_A, SWITCH_B: NAME_B}
    (request,) = inventory.requests
    assert request.method == "POST"
    assert request.url.path == "/internal/devices/batch"
    assert request.headers["X-Internal-Token"] == "test-token"
    assert "Authorization" not in request.headers
    assert inventory.asked() == [[str(SWITCH_A), str(SWITCH_B)]]


async def test_a_device_inventory_does_not_return_gets_no_name():
    inventory = Inventory({SWITCH_A: NAME_A})
    async with inventory.lifespan():
        assert await fetch_device_names([SWITCH_A, SWITCH_B]) == {SWITCH_A: NAME_A}


async def test_a_device_the_read_did_not_ask_for_is_left_out():
    stranger = uuid.uuid4()
    inventory = Inventory(
        answer=lambda request: httpx.Response(
            200,
            json=[{"id": str(SWITCH_A), "name": NAME_A}, {"id": str(stranger), "name": "other"}],
        )
    )
    async with inventory.lifespan():
        assert await fetch_device_names([SWITCH_A]) == {SWITCH_A: NAME_A}


@pytest.mark.parametrize("blank", [" ", "   ", "\t", " \n "], ids=repr)
async def test_a_name_of_only_white_space_is_no_name_and_the_others_still_answer(blank, caplog):
    inventory = Inventory({SWITCH_A: blank, SWITCH_B: NAME_B})
    with caplog.at_level(logging.WARNING, logger="app.services.device_names"):
        async with inventory.lifespan():
            assert await fetch_device_names([SWITCH_A, SWITCH_B]) == {SWITCH_B: NAME_B}
    assert [r for r in caplog.records if r.name == "app.services.device_names"] == []


async def test_a_name_is_passed_on_exactly_as_inventory_holds_it():
    padded = "  core sw 01 \t"
    inventory = Inventory({SWITCH_A: padded})
    async with inventory.lifespan():
        assert await fetch_device_names([SWITCH_A]) == {SWITCH_A: padded}


async def test_more_ids_than_one_batch_takes_are_asked_in_batches(monkeypatch):
    monkeypatch.setattr(device_names, "INVENTORY_BATCH_MAX_IDS", 2)
    ids = [uuid.uuid4() for _ in range(5)]
    inventory = Inventory({d: f"sw-{i}" for i, d in enumerate(ids)})
    async with inventory.lifespan():
        names = await fetch_device_names(ids)
    assert names == {d: f"sw-{i}" for i, d in enumerate(ids)}
    assert inventory.asked() == [
        [str(d) for d in ids[0:2]],
        [str(d) for d in ids[2:4]],
        [str(ids[4])],
    ]


def _status(code):
    return lambda request: httpx.Response(code, text=BODY_SENTINEL)


def _body(content: bytes):
    return lambda request: httpx.Response(
        200, content=content, headers={"content-type": "application/json"}
    )


def _json(value):
    return lambda request: httpx.Response(200, json=value)


UNUSABLE_ANSWERS = {
    "404": (_status(404), "status 404"),
    "403 token refused": (_status(403), "status 403"),
    "500": (_status(500), "status 500"),
    "503": (_status(503), "status 503"),
    "not JSON": (_body(BODY_SENTINEL.encode()), "not_json"),
    "an object, not a list": (_json({"items": [], "x": BODY_SENTINEL}), "wrong_type"),
    "JSON null": (_body(b"null"), "wrong_type"),
    "an item that is not an object": (_json([BODY_SENTINEL]), "wrong_field"),
    "an item without a name": (_json([{"id": str(SWITCH_A)}]), "wrong_field"),
    "an empty name": (_json([{"id": str(SWITCH_A), "name": ""}]), "wrong_field"),
    "a name that is not text": (_json([{"id": str(SWITCH_A), "name": 7}]), "wrong_field"),
    "an id that is not a UUID": (_json([{"id": BODY_SENTINEL, "name": NAME_A}]), "wrong_field"),
    "an id that is not text": (_json([{"id": 12, "name": NAME_A}]), "wrong_field"),
    "an item without an id": (_json([{"name": NAME_A}]), "wrong_field"),
}


@pytest.mark.parametrize("case", sorted(UNUSABLE_ANSWERS))
async def test_an_unusable_answer_gives_no_names_and_one_warning_without_body_text(case, caplog):
    answer, reason = UNUSABLE_ANSWERS[case]
    inventory = Inventory(answer=answer)
    with caplog.at_level(logging.WARNING, logger="app.services.device_names"):
        async with inventory.lifespan():
            assert await fetch_device_names([SWITCH_A]) == {}
    (record,) = [r for r in caplog.records if r.name == "app.services.device_names"]
    assert record.levelno == logging.WARNING
    assert record.action == "wiring_switch_names_unavailable"
    assert record.reason == reason
    assert BODY_SENTINEL not in record.getMessage()


async def test_one_bad_item_among_good_ones_gives_no_names():
    inventory = Inventory(
        answer=_json([{"id": str(SWITCH_A), "name": NAME_A}, {"id": str(SWITCH_B), "name": None}])
    )
    async with inventory.lifespan():
        assert await fetch_device_names([SWITCH_A, SWITCH_B]) == {}


async def test_a_transport_error_gives_no_names(caplog):
    def refuse(request):
        raise httpx.ConnectError(BODY_SENTINEL, request=request)

    with caplog.at_level(logging.WARNING, logger="app.services.device_names"):
        async with internal_client_lifespan(transport=httpx.MockTransport(refuse)):
            assert await fetch_device_names([SWITCH_A]) == {}
    (record,) = [r for r in caplog.records if r.name == "app.services.device_names"]
    assert record.reason == "ConnectError"
    assert BODY_SENTINEL not in record.getMessage()


async def test_an_answer_past_the_deadline_gives_no_names(monkeypatch, caplog):
    monkeypatch.setattr(device_names, "SWITCH_NAMES_DEADLINE_SECONDS", 0.05)

    async def slow(request):
        await asyncio.sleep(5)
        return httpx.Response(200, json=[{"id": str(SWITCH_A), "name": NAME_A}])

    with caplog.at_level(logging.WARNING, logger="app.services.device_names"):
        async with internal_client_lifespan(transport=httpx.MockTransport(slow)):
            assert await fetch_device_names([SWITCH_A]) == {}
    (record,) = [r for r in caplog.records if r.name == "app.services.device_names"]
    assert record.reason in {"TimeoutError", "ReadTimeout", "PoolTimeout", "ConnectTimeout"}


async def test_the_deadline_bounds_every_batch_together(monkeypatch):
    """Two batches that each take most of the deadline end past it: no names."""
    monkeypatch.setattr(device_names, "INVENTORY_BATCH_MAX_IDS", 1)
    monkeypatch.setattr(device_names, "SWITCH_NAMES_DEADLINE_SECONDS", 0.3)

    async def each_most_of_it(request):
        await asyncio.sleep(0.2)
        asked = json.loads(request.content)["device_ids"]
        return httpx.Response(200, json=[{"id": d, "name": "sw"} for d in asked])

    async with internal_client_lifespan(transport=httpx.MockTransport(each_most_of_it)):
        assert await fetch_device_names([SWITCH_A, SWITCH_B]) == {}


async def test_no_internal_token_gives_no_names_and_asks_nothing(monkeypatch):
    monkeypatch.setattr(device_names.settings, "internal_api_token", "")
    inventory = Inventory({SWITCH_A: NAME_A})
    async with inventory.lifespan():
        assert await fetch_device_names([SWITCH_A]) == {}
    assert inventory.requests == []


# --- The route, all three layers -------------------------------------------


async def _seed_three_layers(switch: uuid.UUID) -> None:
    async with TestSessionLocal() as s:
        s.add(
            L1ConnectionAssignment(
                reservation_id=RES_ID,
                switch_device_id=switch,
                port_a="eth1",
                port_b="eth2",
                status="ACTIVE",
                intended="ACTIVE",
                attempts=1,
            )
        )
        va = VlanAssignment(
            reservation_id=RES_ID,
            fabric_id=uuid.uuid4(),
            vlan_id=1952,
            switch_device_ids=[str(switch)],
            defined_switch_ids=[str(switch)],
            status="ACTIVE",
        )
        s.add(va)
        await s.flush()
        s.add(
            L2PortAssignment(
                reservation_id=RES_ID,
                vlan_assignment_id=va.id,
                switch_device_id=switch,
                port="eth3",
                status="FAILED",
                intended="ACTIVE",
                attempts=3,
                last_error="add_to_vlan boom",
            )
        )
        s.add(
            RouteAssignment(
                reservation_id=RES_ID,
                device_id=switch,
                routes=[{"destination": "10.0.0.0/24", "next_hop": "10.0.1.1"}],
                status="ACTIVE",
                intended="ACTIVE",
                attempts=1,
            )
        )
        await s.commit()


async def _read_status(client) -> httpx.Response:
    return await client.get(f"/internal/reservations/{RES_ID}/wiring-status", headers=TOKEN_HEADER)


def _names_by_layer_and_switch(body) -> dict[tuple[str, str], str | None]:
    return {(c["layer"], c["switch_device_id"]): c["switch_name"] for c in body["connections"]}


async def test_every_row_of_every_layer_carries_its_switch_name(client, real_names):
    await _seed_three_layers(SWITCH_A)
    await _seed_three_layers(SWITCH_B)
    inventory = Inventory({SWITCH_A: NAME_A, SWITCH_B: NAME_B})
    async with inventory.lifespan():
        resp = await _read_status(client)
    assert resp.status_code == 200
    assert _names_by_layer_and_switch(resp.json()) == {
        (layer, str(switch)): name
        for layer in ("l1", "l2", "l3")
        for switch, name in ((SWITCH_A, NAME_A), (SWITCH_B, NAME_B))
    }
    # Six rows, two switches: one request naming each switch once.
    assert len(inventory.requests) == 1
    assert sorted(inventory.asked()[0]) == sorted([str(SWITCH_A), str(SWITCH_B)])


async def test_the_row_shape_is_the_old_shape_plus_switch_name(client, real_names):
    await _seed_three_layers(SWITCH_A)
    inventory = Inventory({SWITCH_A: NAME_A})
    async with inventory.lifespan():
        body = (await _read_status(client)).json()
    assert set(body) == {"reservation_id", "last_applied_fork_version", "frozen", "connections"}
    for row in body["connections"]:
        assert set(row) == {
            "id",
            "switch_device_id",
            "switch_name",
            "layer",
            "port_a",
            "port_b",
            "physical_connection_id",
            "port",
            "vlan_assignment_id",
            "vlan",
            "route_count",
            "status",
            "intended",
            "attempts",
            "last_error",
            "retryable",
            "in_progress",
            "created_at",
            "released_at",
            "settle_token",
            "settled_by_hand",
        }
        # The id stays where it was, and the name never stands in its place.
        assert row["switch_device_id"] == str(SWITCH_A)
        assert row["switch_name"] == NAME_A
    l2 = next(c for c in body["connections"] if c["layer"] == "l2")
    assert (l2["port"], l2["vlan"], l2["retryable"]) == ("eth3", 1952, True)


async def test_a_switch_gone_from_inventory_answers_null_on_its_rows_only(client, real_names):
    await _seed_three_layers(SWITCH_A)
    await _seed_three_layers(SWITCH_B)
    inventory = Inventory({SWITCH_A: NAME_A})
    async with inventory.lifespan():
        resp = await _read_status(client)
    assert resp.status_code == 200
    names = _names_by_layer_and_switch(resp.json())
    for layer in ("l1", "l2", "l3"):
        assert names[(layer, str(SWITCH_A))] == NAME_A
        assert names[(layer, str(SWITCH_B))] is None


@pytest.mark.parametrize(
    "answer",
    [_status(500), _status(503), _status(403), _status(404), _body(b"<html>"), _json({"a": 1})],
    ids=["500", "503", "403", "404", "not JSON", "wrong type"],
)
async def test_inventory_not_answering_usably_leaves_every_name_null_and_answers_200(
    client, real_names, answer
):
    await _seed_three_layers(SWITCH_A)
    inventory = Inventory(answer=answer)
    async with inventory.lifespan():
        resp = await _read_status(client)
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["connections"]) == 3
    assert all(c["switch_name"] is None for c in body["connections"])
    assert BODY_SENTINEL not in resp.text


async def test_inventory_unreachable_leaves_every_name_null_and_answers_200(client, real_names):
    await _seed_three_layers(SWITCH_A)

    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    async with internal_client_lifespan(transport=httpx.MockTransport(refuse)):
        resp = await _read_status(client)
    assert resp.status_code == 200
    assert [c["switch_name"] for c in resp.json()["connections"]] == [None, None, None]


async def test_an_empty_status_asks_inventory_nothing(client, real_names):
    inventory = Inventory({SWITCH_A: NAME_A})
    async with inventory.lifespan():
        resp = await _read_status(client)
    assert resp.status_code == 200
    assert resp.json()["connections"] == []
    assert inventory.requests == []


async def test_the_route_asks_through_the_one_fetcher(client, _inventory_names_no_switch):
    """The route's names come from `device_names.fetch_device_names` alone: the suite's
    stand-in sees the one call with each row's switch, and its empty answer is null."""
    await _seed_three_layers(SWITCH_A)
    resp = await _read_status(client)
    assert resp.status_code == 200
    assert _inventory_names_no_switch.asked == [[str(SWITCH_A)] * 3]
    assert all(c["switch_name"] is None for c in resp.json()["connections"])


async def test_the_name_read_runs_with_no_database_transaction_open(client, monkeypatch):
    """The route's session gives its pooled connection back before it waits on
    inventory (WIRE-STATUS-12): when the name read runs, the request's session is in
    no transaction, and the rows and the wiring state read before it still answer."""
    sessions: list[AsyncSession] = []

    async def remembered_db():
        async with TestSessionLocal() as session:
            sessions.append(session)
            yield session

    app.dependency_overrides[get_db] = remembered_db
    in_transaction_during_read: list[list[bool]] = []

    async def names_noting_the_session(device_ids):
        in_transaction_during_read.append([s.in_transaction() for s in sessions])
        return dict.fromkeys(device_ids, NAME_A)

    monkeypatch.setattr(device_names, "fetch_device_names", names_noting_the_session)
    await _seed_three_layers(SWITCH_A)
    async with TestSessionLocal() as s:
        s.add(
            ReservationWiringState(reservation_id=RES_ID, last_applied_fork_version=7, frozen=True)
        )
        await s.commit()

    resp = await _read_status(client)
    assert resp.status_code == 200
    assert in_transaction_during_read == [[False]]
    body = resp.json()
    assert (body["last_applied_fork_version"], body["frozen"]) == (7, True)
    assert [c["switch_name"] for c in body["connections"]] == [NAME_A] * 3
    assert {c["layer"] for c in body["connections"]} == {"l1", "l2", "l3"}


@pytest.mark.parametrize("layer", ["l1", "l2", "l3"])
@pytest.mark.parametrize("intended", ["ACTIVE", "RELEASED"])
@pytest.mark.parametrize(
    ("status", "claim_minutes", "in_progress"),
    [("FAILED", 5, True), ("FAILED", -5, False), ("FAILED", None, False), ("ACTIVE", None, False)],
    ids=["started", "claim_ended", "failed", "at_rest"],
)
async def test_a_row_is_in_progress_while_its_change_is_being_driven(
    client, real_names, layer, intended, status, claim_minutes, in_progress
):
    """WIRE-STATUS-4: the row reads as in progress, in either direction, until the result is
    recorded or the claim has ended, and no row of another layer does."""
    await _seed_three_layers(SWITCH_A)
    async with TestSessionLocal() as s:
        row = await s.scalar(select(SETTLE_MODELS[layer]))
        row.status, row.intended = status, intended
        if claim_minutes is not None:
            row.claimed_until = datetime.now(timezone.utc) + timedelta(minutes=claim_minutes)
        await s.commit()
    async with Inventory({SWITCH_A: NAME_A}).lifespan():
        rows = (await _read_status(client)).json()["connections"]
    assert {r["layer"] for r in rows if r["in_progress"]} == ({layer} if in_progress else set())
    assert [r["vlan"] for r in rows if r["layer"] == "l2"] == [1952]
