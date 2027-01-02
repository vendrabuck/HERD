"""The one device that stands for a hypervisor in the wiring (issue #2653; INV-HYP-18 to
INV-HYP-20), through the real routes.

Tables: which device may be named, on create and on update; what a named device may not
become, by each route that could change it; and each change of the naming while execution
counts live rows, counts none, or does not answer. Two requests at one moment are
`test_machine_ports_live_pg.py`.
"""

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.models.device import Device
from app.models.hypervisor import Hypervisor
from app.services import live_ledger
from app.services.hypervisor_switch import (
    DRIVER_GIVES_A_SWITCH_DETAIL,
    SWITCH_DEVICE_TYPE_DETAIL,
    SWITCH_DEVICE_UNKNOWN_DETAIL,
    TEMPLATE_GIVES_A_SWITCH_DETAIL,
)
from app.services.live_ledger import HYPERVISOR_SWITCH_LIVE_ROWS_DETAIL, LIVE_ROWS_UNKNOWN_DETAIL
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._machine_lab import INTERNAL, L2, OTHER_TYPES, USER, open_lab

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
async def lab():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # SQLite checks no foreign key unless it is told to.
        await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
    secret = AsyncMock()
    with patch("app.services.hypervisor_service.validate_secret_exists", secret):
        async with open_lab(SessionLocal) as made:
            yield made
    async with engine.begin() as conn:
        await conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        await conn.run_sync(Base.metadata.drop_all)


def _body(name: str, switch: str | None) -> dict:
    return {
        "name": name,
        "endpoint": "https://h",
        "hypervisor_type": "proxmox",
        "secret_id": str(uuid.uuid4()),
        "switch_device_id": switch,
    }


async def _named() -> dict[str, str | None]:
    async with SessionLocal() as db:
        rows = await db.execute(select(Hypervisor.name, Hypervisor.switch_device_id))
        return {name: device and str(device) for name, device in rows}


async def test_a_hypervisor_names_its_switch_device_on_every_read(lab):
    device = await lab.device("bridge")
    made = (await lab.send("POST", "/hypervisors", 201, json=_body("h", device["id"]))).json()
    assert made["switch_device_id"] == device["id"]
    path = f"/hypervisors/{made['id']}"
    assert (await lab.send("GET", path, 200)).json() == made
    assert (await lab.send("GET", "/hypervisors", 200)).json()["items"] == [made]
    internal = (await lab.send("GET", f"{path}/internal", 200, headers=INTERNAL)).json()
    assert internal["switch_device_id"] == device["id"]
    # Administrators alone, as every hypervisor route.
    lab.caller = dict(USER)
    for method, target in (("GET", path), ("GET", "/hypervisors"), ("PUT", path)):
        await lab.send(method, target, 403, json={"switch_device_id": None})
    assert await _named() == {"h": device["id"]}


@pytest.mark.parametrize("way", ["create", "update"])
@pytest.mark.parametrize(
    "what", ["no device", "an instance", "a port's id", *(t for t in OTHER_TYPES if t[0] != "H")]
)
async def test_only_a_layer_2_switch_can_be_named(lab, way, what):
    machine = await lab.machine((await lab.dynamic())["id"], "net1")
    if what == "no device":
        wanted = str(uuid.uuid4())
    elif what == "an instance":
        wanted = machine["id"]
    elif what == "a port's id":
        wanted = (await lab.ports(machine["id"]))[0]["id"]
    else:
        wanted = (await lab.device("d", what))["id"]
    before = await _named()
    if way == "create":
        resp = await lab.send("POST", "/hypervisors", 422, json=_body("new", wanted))
    else:
        path = f"/hypervisors/{await lab.hypervisor('h')}"
        before = await _named()
        body = {"switch_device_id": wanted, "description": "x"}
        resp = await lab.send("PUT", path, 422, json=body)
        assert (await lab.send("GET", path, 200)).json()["description"] is None
    unknown = what in ("no device", "a port's id")
    expected = SWITCH_DEVICE_UNKNOWN_DETAIL if unknown else SWITCH_DEVICE_TYPE_DETAIL
    assert resp.json()["detail"] == expected
    assert await _named() == before


@pytest.mark.parametrize("way", ["create", "update"])
async def test_a_device_stands_for_one_hypervisor(lab, way):
    device = await lab.device("bridge")
    await lab.send("POST", "/hypervisors", 201, json=_body("first", device["id"]))
    if way == "create":
        resp = await lab.send("POST", "/hypervisors", 409, json=_body("second", device["id"]))
    else:
        path = f"/hypervisors/{await lab.hypervisor('second')}"
        resp = await lab.send("PUT", path, 409, json={"switch_device_id": device["id"]})
    assert resp.json()["detail"] == ("Hypervisor 'first' already names this device as its switch")
    assert {n: d for n, d in (await _named()).items() if d} == {"first": device["id"]}
    # A taken name is still a taken name.
    other = await lab.device("other")
    resp = await lab.send("POST", "/hypervisors", 409, json=_body("first", other["id"]))
    assert resp.json()["detail"] == "Hypervisor with name 'first' already exists"


async def test_an_update_names_changes_and_clears_the_switch_device(lab):
    one, two = [(await lab.device(n))["id"] for n in ("one", "two")]
    path, found = f"/hypervisors/{await lab.hypervisor('h')}", []
    for value in (one, one, two, None, None, one):
        resp = await lab.send("PUT", path, 200, json={"switch_device_id": value})
        found.append(resp.json()["switch_device_id"])
    assert found == [one, one, two, None, None, one]
    resp = await lab.send("PUT", path, 200, json={"description": "x"})
    assert (resp.json()["switch_device_id"], resp.json()["description"]) == (one, "x")
    await lab.send("PUT", f"/hypervisors/{uuid.uuid4()}", 404, json={"switch_device_id": one})


LIVE = {"no live row": 0, "a live row": 2, "no answer": None}
CHANGES = {
    # stored, sent, whether what was named is given up
    "name the first": (None, "one", False),
    "name the same": ("one", "one", False),
    "name another": ("one", "two", True),
    "clear it": ("one", None, True),
    "clear nothing": (None, None, False),
    "do not send it": ("one", ..., False),
}


@pytest.mark.parametrize("live", LIVE)
@pytest.mark.parametrize("change", CHANGES)
async def test_a_named_device_is_given_up_only_while_no_instance_lives(
    lab, monkeypatch, live, change
):
    asked = []

    async def live_rows(*, template_id=None, hypervisor_id=None):
        asked.append((template_id, str(hypervisor_id)))
        if LIVE[live] is None:
            raise HTTPException(status_code=503, detail=LIVE_ROWS_UNKNOWN_DETAIL)
        return LIVE[live]

    monkeypatch.setattr(live_ledger, "live_rows", live_rows)
    ids = {n: (await lab.device(n))["id"] for n in ("one", "two")} | {None: None}
    stored, sent, gives_up = CHANGES[change]
    hypervisor = await lab.hypervisor("h", switch_device_id=stored and uuid.UUID(ids[stored]))
    body = (
        {"description": "x"} if sent is ... else {"description": "x", "switch_device_id": ids[sent]}
    )
    resp = await lab.send("PUT", f"/hypervisors/{hypervisor}", json=body)
    assert asked == ([(None, hypervisor)] if gives_up else [])
    if gives_up and LIVE[live] != 0:
        status, detail = (
            (409, HYPERVISOR_SWITCH_LIVE_ROWS_DETAIL)
            if LIVE[live]
            else (503, LIVE_ROWS_UNKNOWN_DETAIL)
        )
        assert (resp.status_code, resp.json()["detail"]) == (status, detail)
        assert await _named() == {"h": ids[stored]}
    else:
        assert resp.status_code == 200, resp.text
        assert await _named() == {"h": ids[stored if sent is ... else sent]}


async def test_a_hypervisor_deleted_while_its_row_is_waited_for_is_unknown(lab):
    device = (await lab.device("bridge"))["id"]
    path = f"/hypervisors/{await lab.hypervisor('h')}"
    gone = AsyncMock(return_value=None)
    with patch("app.services.hypervisor_service._lock_hypervisor_row", gone):
        resp = await lab.send("PUT", path, 404, json={"switch_device_id": device})
    assert resp.json()["detail"] == "Hypervisor not found"
    assert await _named() == {"h": None}


async def test_a_named_device_is_not_deleted_until_it_is_taken_off(lab):
    device = (await lab.device("bridge"))["id"]
    hypervisor = await lab.hypervisor("h", switch_device_id=uuid.UUID(device))
    unused = AsyncMock()
    with patch("app.routers.devices.assert_device_deletable", unused):
        resp = await lab.send("DELETE", f"/devices/{device}", 409)
        assert resp.json()["detail"] == (
            "Cannot delete device: hypervisor 'h' names it as its switch"
        )
        unused.assert_not_awaited()
        # The same when the naming comes between the question and the delete.
        with patch("app.routers.devices.refuse_delete_of_a_switch", AsyncMock()):
            resp = await lab.send("DELETE", f"/devices/{device}", 409)
        assert "hypervisor 'h' names it" in resp.json()["detail"]
        await lab.send("PUT", f"/hypervisors/{hypervisor}", 200, json={"switch_device_id": None})
        await lab.send("DELETE", f"/devices/{device}", 204)


async def test_a_deleted_hypervisor_lets_its_device_go(lab):
    device = (await lab.device("bridge"))["id"]
    hypervisor = await lab.hypervisor("h", switch_device_id=uuid.UUID(device))
    await lab.send("DELETE", f"/hypervisors/{hypervisor}", 204)
    await lab.send("POST", "/hypervisors", 201, json=_body("next", device))
    assert await _named() == {"next": device}


@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("to", [L2, *OTHER_TYPES])
@pytest.mark.parametrize("by", ["the template's driver", "the driver's type"])
async def test_a_named_device_stays_a_layer_2_switch(lab, by, to, named):
    """Each way its connection type could change, to each type. A `Hypervisor` driver is
    refused on a device template by its own rule, whoever names the device."""
    device = await lab.device("bridge")
    await lab.device("another")
    if named:
        await lab.hypervisor("h", switch_device_id=uuid.UUID(device["id"]))
    if by == "the template's driver":
        body = {"driver_id": await lab.driver(to)}
        resp = await lab.send("PUT", f"/templates/{device['template_id']}", json=body)
        detail = TEMPLATE_GIVES_A_SWITCH_DETAIL
    else:
        body = {"connection_type": to}
        resp = await lab.send("PUT", f"/drivers/{device['driver_id']}", json=body)
        detail = DRIVER_GIVES_A_SWITCH_DETAIL
    now = (await lab.send("GET", f"/devices/{device['id']}", 200)).json()["connection_type"]
    if to == "Hypervisor":
        assert (resp.status_code, now) == (422 if "template" in by else 409, L2)
        assert "Hypervisor-type driver" in resp.json()["detail"]
    elif named and to != L2:
        assert (resp.status_code, resp.json()["detail"], now) == (409, detail, L2)
    else:
        assert (resp.status_code, now) == (200, to), resp.text


@pytest.mark.parametrize("by", ["the template's driver", "the driver's type"])
async def test_a_device_nobody_names_may_change_its_type_beside_a_named_one(lab, by):
    bridge, other = await lab.device("bridge"), await lab.device("other")
    await lab.hypervisor("h", switch_device_id=uuid.UUID(bridge["id"]))
    if by == "the template's driver":
        body = {"driver_id": await lab.driver("Management")}
        await lab.send("PUT", f"/templates/{other['template_id']}", 200, json=body)
    else:
        body = {"connection_type": "Management"}
        await lab.send("PUT", f"/drivers/{other['driver_id']}", 200, json=body)
    read = (await lab.send("GET", f"/devices/{other['id']}", 200)).json()
    assert read["connection_type"] == "Management"


async def test_other_edits_of_a_named_device_its_template_and_its_driver_go_on(lab):
    device = await lab.device("bridge")
    await lab.hypervisor("h", switch_device_id=uuid.UUID(device["id"]))
    await lab.send("PUT", f"/devices/{device['id']}", 200, json={"name": "renamed"})
    path = f"/templates/{device['template_id']}"
    await lab.send("PUT", path, 200, json={"vendor": "w", "driver_id": device["driver_id"]})
    body = {"name": "other", "connection_type": L2}
    await lab.send("PUT", f"/drivers/{device['driver_id']}", 200, json=body)
    async with SessionLocal() as db:
        assert (await db.get(Device, uuid.UUID(device["id"]))).name == "renamed"


async def test_a_named_device_is_no_device_under_test(lab):
    """The list of devices under test, the one a user's list always is, leaves it out."""
    device = await lab.device("bridge")
    await lab.hypervisor("h", switch_device_id=uuid.UUID(device["id"]))
    listed = (await lab.send("GET", "/devices?dut_only=true", 200)).json()
    assert listed["items"] == []
    assert [d["id"] for d in (await lab.send("GET", "/devices", 200)).json()["items"]] == [
        device["id"]
    ]
