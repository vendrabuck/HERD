"""The names of the devices at the ends of the cables `GET /connections` answers
(TOPO-CONN-15, issue #2154), through the service's own route.

A regular user reads the name of the device their device is cabled to and, beside its id
and port, nothing else about it; a device they may not read is named only from a device
under test they may read; and no request names a device that no cable of theirs reaches.
Inventory is stood in for by one ``httpx.MockTransport`` behind the real
``call_service``: it answers the caller's visible ids from their own token, and the
internal batch read with every field the real one has, so a field that leaked would be
seen here.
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
from app.services.device_types import CableEnd, answered_name
from herd_common.internal_client import internal_client_lifespan
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TOKEN = "test-internal-token"
BEARER = {"Authorization": "Bearer the-callers-own-token"}
USER_ID = uuid.uuid4()
# A device whose entry in the batch answer holds no `connection_type` at all.
LEFT_OUT = "(field left out)"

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
        self.types: dict[uuid.UUID, str | None] = {}
        # Fields a scripted answer leaves out of every device.
        self.left_out: set[str] = set()
        self.visible: set[uuid.UUID] = set()
        self.name_calls: list[list[uuid.UUID]] = []
        self.visibility_calls = 0
        # Per batch call, in order: an answer in place of the scripted names.
        self.name_answers: list[httpx.Response | Exception | None] = []

    def device(
        self, name: str, *, visible: bool = False, kind: str | None = "Management"
    ) -> uuid.UUID:
        device_id = uuid.uuid4()
        self.names[device_id] = name
        self.types[device_id] = kind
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
                    k: v
                    for k, v in {
                        "id": str(d),
                        "name": self.names[d],
                        "connection_type": self.types[d],
                        "status": "MAINTENANCE",
                    }.items()
                    if k not in self.left_out and v != LEFT_OUT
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
    switch = inventory.device("core-sw", kind="Layer 2 Switch")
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


SWITCHES = ("Layer 1 Switch", "Layer 2 Switch", "Layer 3 Switch")
# What inventory may say of the near end, a device the caller sees: each connection type
# it accepts, null (a template with no driver), no field at all, and strings that are no
# type of today's.
NEAR_KINDS = (
    "Management", *SWITCHES, "Hypervisor", None, LEFT_OUT, "", "A Kind Added Later"
)  # fmt: skip
FAR_ENDS = ("visible", "hidden DUT", "hidden switch", "deleted")


def _expected_far_end(role: str, near_kind: str | None, far: str) -> tuple[str | None, bool]:
    """The far end's name and readable flag, by the owner's rule (2026-12-22)."""
    if far == "deleted":
        return None, role != "user"
    if role != "user" or far == "visible":
        return "far", True
    return ("far" if near_kind == "Management" else None), False


@pytest.mark.parametrize("near_side", ["a", "b"])
@pytest.mark.parametrize("far", FAR_ENDS)
@pytest.mark.parametrize("near_kind", NEAR_KINDS)
@pytest.mark.parametrize("role", ["user", "admin", "superadmin"])
async def test_a_hidden_far_end_is_named_only_when_the_near_end_is_a_device_under_test(
    inventory, as_role, role, near_kind, far, near_side
):
    near = inventory.device("near", visible=True, kind=near_kind)
    if far == "deleted":
        other = uuid.uuid4()
    else:
        far_kind = "Layer 2 Switch" if far == "hidden switch" else "Management"
        other = inventory.device("far", visible=far == "visible", kind=far_kind)
    ends = [(near, "n1"), (other, "f1")]
    await _cable(*(ends[0] + ends[1] if near_side == "a" else ends[1] + ends[0]))

    answer = await _list(as_role(role), device_id=str(near))
    (item,) = answer["items"]
    far_side = "b" if near_side == "a" else "a"
    name, readable = _expected_far_end(role, near_kind, far)
    assert item[f"device_{far_side}_name"] == name
    assert item[f"device_{far_side}_visible"] is readable
    # The row itself is what it was: the far end's id and port, whoever asks.
    assert item[f"device_{far_side}_id"] == str(other)
    assert item[f"port_{far_side}"] == "f1"
    assert item[f"device_{near_side}_name"] == "near"
    assert item[f"device_{near_side}_visible"] is True
    if name is None:
        assert '"far"' not in json.dumps(answer)
    # One read brought the names and the kinds.
    assert len(inventory.name_calls) == 1


@pytest.mark.parametrize("other_is_dut", [True, False])
def test_with_both_ends_hidden_neither_is_named(other_is_dut):
    """The list returns no such row to a regular user; the rule itself withholds too."""
    end, other = CableEnd("secret", True), CableEnd("other", other_is_dut)
    assert answered_name(end, False, other, False) is None
    # The same two ends with the other one visible: only its being a DUT names this one.
    assert answered_name(end, False, other, True) == ("secret" if other_is_dut else None)


async def test_a_cable_between_two_hidden_devices_is_an_admins_only(inventory, as_role):
    inventory.device("mine", visible=True)
    a, b = inventory.device("secret-dut"), inventory.device("secret-sw", kind=SWITCHES[0])
    await _cable(a, "p1", b, "p2")
    for params in ({}, {"device_id": str(a)}, {"device_id": str(b)}):
        answer = await _list(as_role("user"), **params)
        assert (answer["items"], answer["total"]) == ([], 0)
        (item,) = (await _list(as_role("admin"), **params))["items"]
        assert (item["device_a_name"], item["device_b_name"]) == ("secret-dut", "secret-sw")


async def test_one_device_is_named_on_the_dut_s_cable_and_not_on_the_switch_s(inventory, as_role):
    """The rule is a row's: a hidden switch the user's own device is cabled to keeps no
    name on its cable to a switch they share."""
    dut = inventory.device("dut-1", visible=True)
    shared = inventory.device("shared-sw", visible=True, kind="Layer 2 Switch")
    hidden = inventory.device("hidden-sw", kind="Layer 2 Switch")
    await _cable(dut, "eth0", hidden, "p1")
    await _cable(hidden, "p2", shared, "p1")
    items = (await _list(as_role("user")))["items"]
    named = {
        i[f"port_{s}"]: i[f"device_{s}_name"]
        for i in items
        for s in "ab"
        if i[f"device_{s}_id"] == str(hidden)
    }
    assert named == {"p1": "hidden-sw", "p2": None}


@pytest.mark.parametrize("role", ["user", "admin"])
async def test_a_kind_that_was_not_answered_withholds_the_hidden_name_only(
    inventory, as_role, role
):
    dut = inventory.device("dut-1", visible=True)
    await _cable(dut, "eth0", inventory.device("hidden-sw", kind="Layer 2 Switch"), "p1")
    inventory.left_out = {"connection_type"}
    (item,) = (await _list(as_role(role)))["items"]
    assert item["device_a_name"] == "dut-1"
    assert item["device_b_name"] == (None if role == "user" else "hidden-sw")


async def test_a_near_end_whose_batch_failed_withholds_the_hidden_name(
    inventory, as_role, monkeypatch
):
    monkeypatch.setattr(device_types, "INVENTORY_BATCH_MAX_IDS", 1)
    hidden = inventory.device("hidden-sw", kind="Layer 2 Switch")
    await _cable(hidden, "p1", inventory.device("dut-1", visible=True), "eth0")
    inventory.name_answers = [None, httpx.Response(500)]
    (item,) = (await _list(as_role("user")))["items"]
    assert inventory.name_calls[0] == [hidden]
    assert item["device_a_name"] is item["device_b_name"] is None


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
        httpx.Response(200, json=[{"id": str(uuid.uuid4()), "name": "x", "connection_type": 7}]),
    ],
    ids=[
        "refused",
        "timeout",
        "503",
        "not-json",
        "not-a-list",
        "no-id",
        "bad-id",
        "bad-name",
        "bad-kind",
    ],  # fmt: skip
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

    async def slow(device_ids, *fields):
        nonlocal now
        now += seconds_a_batch
        # Turns of the loop, in which a deadline that has passed cancels this read.
        for _ in range(10):
            await asyncio.sleep(0)
        return {d: {"name": "named", "connection_type": None} for d in device_ids}

    monkeypatch.setattr(device_types, "INVENTORY_BATCH_MAX_IDS", 2)
    monkeypatch.setattr(device_types, "_read_batch", slow)
    ids = [uuid.uuid4() for _ in range(4)]
    with monkeypatch.context() as clock:
        clock.setattr(asyncio.get_running_loop(), "time", lambda: now)
        ends = await device_types.fetch_cable_ends(ids)
    assert list(ends) == ids[: 2 * batches_named]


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

    monkeypatch.setattr(route, "fetch_cable_ends", noting)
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
