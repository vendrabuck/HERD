"""The names of the devices at the ends of the cables `GET /connections` answers
(TOPO-CONN-15, issue #2154), through the service's own route.

A regular user reads the name of the device their device is cabled to and nothing else
about it, and no request names a device that no cable of theirs reaches. Inventory is
stood in for by one ``httpx.MockTransport`` behind the real ``call_service``: it answers
the caller's visible ids from their own token, and the internal batch read with every
field the real one has, so a field that leaked would be seen here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid

import httpx
import pytest
from app.config import settings
from app.database import Base, get_db
from app.dependencies import get_current_user_payload
from app.main import app
from app.models.connection import Connection
from app.services import device_types
from herd_common.internal_client import internal_client_lifespan
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TOKEN = "test-internal-token"
BEARER = {"Authorization": "Bearer the-callers-own-token"}
USER_ID = uuid.uuid4()

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


class Inventory:
    """Inventory's two reads, scripted."""

    def __init__(self) -> None:
        self.names: dict[uuid.UUID, str] = {}
        self.visible: set[uuid.UUID] = set()
        self.name_calls: list[list[uuid.UUID]] = []
        self.visibility_calls = 0
        # Per batch call, in order: an answer in place of the scripted names.
        self.name_answers: list[httpx.Response | Exception | None] = []

    def device(self, name: str, *, visible: bool = False) -> uuid.UUID:
        device_id = uuid.uuid4()
        self.names[device_id] = name
        if visible:
            self.visible.add(device_id)
        return device_id

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/device-groups/visible-devices":
            self.visibility_calls += 1
            assert request.headers["Authorization"] == BEARER["Authorization"]
            assert request.url.params["user_id"] == str(USER_ID)
            return httpx.Response(200, json={"device_ids": [str(d) for d in self.visible]})
        assert request.url.path == "/internal/devices/batch"
        assert request.headers["X-Internal-Token"] == TOKEN
        ids = [uuid.UUID(d) for d in json.loads(request.content)["device_ids"]]
        self.name_calls.append(ids)
        scripted = self.name_answers.pop(0) if self.name_answers else None
        if isinstance(scripted, Exception):
            raise scripted
        if scripted is not None:
            return scripted
        return httpx.Response(
            200,
            json=[
                {
                    "id": str(d),
                    "name": self.names[d],
                    "connection_type": "Layer 2 Switch",
                    "status": "MAINTENANCE",
                }
                for d in ids
                if d in self.names
            ],
        )


@pytest.fixture
async def inventory():
    fake = Inventory()
    async with internal_client_lifespan(transport=httpx.MockTransport(fake.handler)):
        yield fake


@pytest.fixture
async def as_role():
    """A client of the route as a user or an admin; the sessions it used."""
    sessions = []

    async def db():
        async with TestSessionLocal() as session:
            sessions.append(session)
            yield session

    app.dependency_overrides[get_db] = db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

        def use(role: str) -> AsyncClient:
            app.dependency_overrides[get_current_user_payload] = lambda: {
                "sub": str(USER_ID),
                "username": "someone",
                "role": role,
            }
            client.sessions = sessions
            return client

        yield use
    app.dependency_overrides.clear()


async def _cable(a: uuid.UUID, port_a: str, b: uuid.UUID, port_b: str) -> uuid.UUID:
    async with TestSessionLocal() as db:
        row = Connection(device_a_id=a, port_a=port_a, device_b_id=b, port_b=port_b, created_by="s")
        db.add(row)
        await db.commit()
        return row.id


async def _list(client: AsyncClient, **params) -> dict:
    resp = await client.get("/connections", params=params, headers=BEARER)
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.parametrize("dut_side", ["a", "b"])
async def test_a_regular_user_reads_the_far_ends_name_and_nothing_else_about_it(
    inventory, as_role, dut_side
):
    dut = inventory.device("dut-1", visible=True)
    switch = inventory.device("core-sw")
    ends = [(dut, "eth0"), (switch, "p7")]
    await _cable(*(ends[0] + ends[1] if dut_side == "a" else ends[1] + ends[0]))

    (item,) = (await _list(as_role("user"), device_id=str(dut)))["items"]

    far_side = "b" if dut_side == "a" else "a"
    # The whole answer about the switch: its id and port, which the cable always held,
    # its name, and that the caller may not read it.
    assert set(item) == {
        "id", "device_a_id", "port_a", "device_b_id", "port_b", "connection_type", "notes",
        "sharing", "created_by", "created_at", "modified_by", "updated_at",
        "device_a_name", "device_a_visible", "device_b_name", "device_b_visible",
    }  # fmt: skip
    assert item[f"device_{far_side}_id"] == str(switch)
    assert item[f"port_{far_side}"] == "p7"
    assert item[f"device_{far_side}_name"] == "core-sw"
    assert item[f"device_{far_side}_visible"] is False
    assert item[f"device_{dut_side}_name"] == "dut-1"
    assert item[f"device_{dut_side}_visible"] is True
    assert "MAINTENANCE" not in json.dumps(item)
    assert "Layer 2 Switch" not in json.dumps(item)


async def test_a_far_end_the_caller_may_read_is_marked_visible(inventory, as_role):
    dut = inventory.device("dut-1", visible=True)
    granted = inventory.device("granted-sw", visible=True)
    await _cable(dut, "eth0", granted, "p1")
    (item,) = (await _list(as_role("user"), device_id=str(dut)))["items"]
    assert (item["device_b_name"], item["device_b_visible"]) == ("granted-sw", True)


async def test_no_request_names_a_device_the_caller_has_no_cable_to(inventory, as_role):
    """Asked for by id, with and without cables of its own: nothing is answered, and
    inventory is never asked for its name."""
    dut = inventory.device("dut-1", visible=True)
    mine = inventory.device("my-switch")
    others_dut = inventory.device("others-dut")
    others_switch = inventory.device("secret-switch")
    uncabled = inventory.device("secret-spare")
    await _cable(dut, "eth0", mine, "p1")
    await _cable(others_dut, "eth0", others_switch, "p1")

    client = as_role("user")
    for asked in (others_switch, others_dut, uncabled, uuid.uuid4()):
        resp = await client.get("/connections", params={"device_id": str(asked)}, headers=BEARER)
        assert resp.status_code == 200
        assert resp.json() == {"items": [], "total": 0, "skip": 0, "limit": 50}
    assert inventory.name_calls == []

    whole = await _list(client)
    assert whole["total"] == 1
    assert "secret" not in json.dumps(whole)
    assert "others-dut" not in json.dumps(whole)
    assert [set(call) for call in inventory.name_calls] == [{dut, mine}]


async def test_a_name_goes_with_its_cable(inventory, as_role):
    """A switch the caller's device was cabled to once is named no longer."""
    dut = inventory.device("dut-1", visible=True)
    switch = inventory.device("former-switch")
    cable = await _cable(dut, "eth0", switch, "p1")
    client = as_role("user")
    assert (await _list(client, device_id=str(switch)))["items"][0]["device_b_name"] == (
        "former-switch"
    )
    async with TestSessionLocal() as db:
        await db.execute(delete(Connection).where(Connection.id == cable))
        await db.commit()
    for params in ({"device_id": str(switch)}, {"device_id": str(dut)}, {}):
        answer = await _list(client, **params)
        assert answer["items"] == []
        assert "former-switch" not in json.dumps(answer)


async def test_a_caller_who_loses_the_device_loses_the_name(inventory, as_role):
    dut = inventory.device("dut-1", visible=True)
    switch = inventory.device("core-sw")
    await _cable(dut, "eth0", switch, "p1")
    client = as_role("user")
    assert (await _list(client))["total"] == 1
    inventory.visible.clear()
    assert (await _list(client, device_id=str(switch)))["items"] == []


async def test_an_admin_reads_every_name_with_no_visibility_lookup(inventory, as_role):
    a, b = inventory.device("sw-a"), inventory.device("sw-b")
    await _cable(a, "p1", b, "p2")
    (item,) = (await _list(as_role("admin")))["items"]
    assert (item["device_a_name"], item["device_b_name"]) == ("sw-a", "sw-b")
    assert item["device_a_visible"] is item["device_b_visible"] is True
    assert inventory.visibility_calls == 0


async def test_a_device_inventory_does_not_return_is_null_and_a_blank_name_is_kept(
    inventory, as_role
):
    dut = inventory.device("dut-1", visible=True)
    await _cable(dut, "eth0", uuid.uuid4(), "p1")
    await _cable(dut, "eth1", inventory.device("  "), "p2")
    items = (await _list(as_role("user")))["items"]
    assert {i["port_a"]: i["device_b_name"] for i in items} == {"eth0": None, "eth1": "  "}


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("secret-host refused"),
        httpx.ReadTimeout("slow"),
        httpx.Response(503, json={"detail": "secret-detail"}),
        httpx.Response(200, content=b"<html>"),
        httpx.Response(200, json={"items": []}),
        httpx.Response(200, json=[{"name": "no id"}]),
        httpx.Response(200, json=[{"id": "not-a-uuid", "name": "x"}]),
        httpx.Response(200, json=[{"id": str(uuid.uuid4()), "name": 7}]),
    ],
    ids=["refused", "timeout", "503", "not-json", "not-a-list", "no-id", "bad-id", "bad-name"],
)
async def test_a_failed_name_read_costs_the_name_and_never_the_cable(
    inventory, as_role, caplog, failure
):
    dut = inventory.device("dut-1", visible=True)
    switch = inventory.device("core-sw")
    cable = await _cable(dut, "eth0", switch, "p7")
    inventory.name_answers = [failure]
    with caplog.at_level(logging.WARNING):
        answer = await _list(as_role("user"), device_id=str(dut))
    (item,) = answer["items"]
    assert answer["total"] == 1
    assert item["id"] == str(cable)
    assert (item["device_b_id"], item["port_b"]) == (str(switch), "p7")
    assert item["device_a_name"] is item["device_b_name"] is None
    assert (item["device_a_visible"], item["device_b_visible"]) == (True, False)
    assert [r.message for r in caplog.records].count("cable_device_names_unavailable") == 1
    assert "secret" not in "".join(str(r.__dict__) for r in caplog.records)


async def test_no_internal_token_costs_the_name_only(inventory, as_role, monkeypatch):
    dut = inventory.device("dut-1", visible=True)
    await _cable(dut, "eth0", inventory.device("core-sw"), "p1")
    monkeypatch.setattr(settings, "internal_api_token", "")
    (item,) = (await _list(as_role("user")))["items"]
    assert item["device_b_name"] is None
    assert inventory.name_calls == []


async def test_a_name_read_that_hangs_is_given_up_at_the_deadline(inventory, as_role, monkeypatch):
    async def never(*args, **kwargs):
        await asyncio.Event().wait()

    dut = inventory.device("dut-1", visible=True)
    await _cable(dut, "eth0", inventory.device("core-sw"), "p1")
    monkeypatch.setattr(device_types, "DEVICE_NAMES_DEADLINE_SECONDS", 0.01)
    monkeypatch.setattr(device_types, "_read_batch", never)
    # The outer bound only turns a missing deadline into a failure instead of a hang.
    answer = await asyncio.wait_for(_list(as_role("user")), 30)
    (item,) = answer["items"]
    assert item["device_b_name"] is None


@pytest.mark.parametrize(("seconds_a_batch", "batches_named"), [(1.9, 2), (2.5, 1)])
async def test_the_deadline_is_four_seconds_for_every_batch_together(
    monkeypatch, seconds_a_batch, batches_named
):
    """Two batches, each inside 4 seconds: both are named when their sum is too, and only
    the first when it is not. The loop's clock is the test's own and moves only when a
    batch is read, so the host's speed decides nothing."""
    now = 1000.0

    async def slow(device_ids, field):
        nonlocal now
        now += seconds_a_batch
        # Turns of the loop, in which a deadline that has passed cancels this read.
        for _ in range(10):
            await asyncio.sleep(0)
        return {d: "named" for d in device_ids}

    monkeypatch.setattr(device_types, "INVENTORY_BATCH_MAX_IDS", 2)
    monkeypatch.setattr(device_types, "_read_batch", slow)
    ids = [uuid.uuid4() for _ in range(4)]
    with monkeypatch.context() as clock:
        clock.setattr(asyncio.get_running_loop(), "time", lambda: now)
        names = await device_types.fetch_device_names(ids)
    assert list(names) == ids[: 2 * batches_named]


async def test_forty_cables_cost_one_name_read(inventory, as_role):
    dut = inventory.device("dut-1", visible=True)
    switches = [inventory.device(f"sw-{n}") for n in range(8)]
    for n in range(40):
        await _cable(dut, f"eth{n}", switches[n % 8], f"p{n}")
    items = (await _list(as_role("user"), device_id=str(dut)))["items"]
    assert {i["port_a"]: i["device_b_name"] for i in items} == {
        f"eth{n}": f"sw-{n % 8}" for n in range(40)
    }
    # Each distinct device once, in one request.
    assert [sorted(call) for call in inventory.name_calls] == [sorted([dut, *switches])]
    assert inventory.visibility_calls == 1


async def test_more_ends_than_a_batch_takes_are_named_in_two_and_one_failing_keeps_the_other(
    inventory, as_role, monkeypatch
):
    monkeypatch.setattr(device_types, "INVENTORY_BATCH_MAX_IDS", 3)
    dut = inventory.device("dut-1", visible=True)
    for n in range(4):
        await _cable(dut, f"eth{n}", inventory.device(f"sw-{n}"), "p1")
    client = as_role("user")
    assert all(i["device_b_name"] for i in (await _list(client))["items"])
    assert [len(call) for call in inventory.name_calls] == [3, 2]
    inventory.name_answers = [None, httpx.Response(500)]
    names = [i["device_b_name"] for i in (await _list(client))["items"]]
    assert len(names) == 4
    assert names.count(None) == 2


async def test_no_database_connection_is_held_during_the_name_read(inventory, as_role, monkeypatch):
    from app.routes import connections as route

    dut = inventory.device("dut-1", visible=True)
    await _cable(dut, "eth0", inventory.device("core-sw"), "p1")
    client = as_role("user")
    held: list[bool] = []

    async def noting(device_ids):
        held.extend(s.in_transaction() for s in client.sessions)
        return {}

    monkeypatch.setattr(route, "fetch_device_names", noting)
    await _list(client)
    assert held == [False]


async def test_the_internal_list_and_the_single_read_carry_no_names(inventory, as_role):
    dut = inventory.device("dut-1", visible=True)
    cable = await _cable(dut, "eth0", inventory.device("core-sw"), "p1")
    client = as_role("user")
    single = await client.get(f"/connections/{cable}", headers=BEARER)
    internal = await client.get("/connections/internal", headers={"X-Internal-Token": TOKEN})
    assert single.status_code == internal.status_code == 200
    assert "core-sw" not in single.text + internal.text
    assert inventory.name_calls == []
