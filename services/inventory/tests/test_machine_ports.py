"""A dynamic instance's ports are the network cards its recipe reported, stored with its
device and gone with it (issue #2653; INV-DYN-13 to INV-DYN-15, INV-TPL-36, INV-TPL-37).

Through the real routes, as tables: every list a create may carry; every write an admin may
try on a port, for an instance with reported cards, one without, and a hand-registered
device; every route that answers a device; and every read of a port, which answers a card as
it answers any other port. What two requests at one moment do is `test_machine_ports_live_pg.py`.
"""

import json
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.models.device import Device
from app.models.port import Port
from app.models.template import DeviceTemplate
from app.services import device_visibility, network_card
from app.services.field_redaction import REDACTED_VALUE
from app.services.network_card import (
    NETWORK_CARD_DELETE_DETAIL,
    NETWORK_CARD_MISSING_DETAIL,
    NETWORK_CARD_TEMPLATE_ID,
    NOT_A_PORT_TEMPLATE_DETAIL,
    PORT_TEMPLATE_UNKNOWN_DETAIL,
    ensure_network_card_template,
)
from app.services.port_service import REPORTED_PORTS_DETAIL
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._machine_lab import CARD_SECTIONS, INTERNAL, USER, open_lab

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)
CARD = str(NETWORK_CARD_TEMPLATE_ID)


@pytest.fixture
async def lab():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with open_lab(SessionLocal) as made:
        yield made
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _count(model) -> int:
    async with SessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(model))).scalar()


# --- What a create may carry ------------------------------------------------------------

SIXTEEN = [f"net{n}" for n in range(16)]
STORED = {
    "no key": ({}, []),
    "null": ({"ports": None}, []),
    "an empty list": ({"ports": []}, []),
    "one card": ({"ports": [{"name": "net1"}]}, ["net1"]),
    "two cards": ({"ports": [{"name": "net1"}, {"name": "net2"}]}, ["net1", "net2"]),
    "the most": ({"ports": [{"name": n} for n in SIXTEEN]}, SIXTEEN),
    "names apart by case": ({"ports": [{"name": "net1"}, {"name": "NET1"}]}, ["NET1", "net1"]),
    "the longest name": ({"ports": [{"name": "n" * 255}]}, ["n" * 255]),
    "a name of other letters": ({"ports": [{"name": "Netz 1 é"}]}, ["Netz 1 é"]),
    "a key it does not know": ({"ports": [{"name": "a", "host_port": "vm/a"}]}, ["a"]),
}


@pytest.mark.parametrize("case", STORED)
async def test_an_instance_has_exactly_the_ports_its_create_carried(lab, case):
    more, names = STORED[case]
    template = await lab.dynamic()
    made = await lab.machine(template["id"], **more)
    ports = await lab.ports(made["id"])
    assert sorted(p["name"] for p in ports) == sorted(names)
    assert made["port_count"] == len(names)
    assert {p["template_id"] for p in ports} <= {CARD}
    assert {p["device_id"] for p in ports} <= {made["id"]}
    assert all(p["field_data"] == {} for p in ports)
    async with SessionLocal() as db:
        device = await db.get(Device, uuid.UUID(made["id"]))
        assert device.ports_reported is bool(names)


REFUSED = {
    "no list": ("net1", ["ports"], "Input should be a valid list"),
    "an object": ({"name": "net1"}, ["ports"], "Input should be a valid list"),
    "one too many": (
        [{"name": n} for n in [*SIXTEEN, "x"]],
        ["ports"],
        "List should have at most 16 items after validation, not 17",
    ),
    "an entry that is no object": (["net1"], ["ports", 0], "Input should be a valid dictionary"),
    "no name": ([{}], ["ports", 0, "name"], "Field required"),
    "a null name": ([{"name": None}], ["ports", 0, "name"], "Input should be a valid string"),
    "a number": ([{"name": 1}], ["ports", 0, "name"], "Input should be a valid string"),
    "an empty name": ([{"name": ""}], ["ports", 0, "name"], "must not be blank"),
    "a blank name": ([{"name": " \t"}], ["ports", 0, "name"], "must not be blank"),
    "a long name": ([{"name": "n" * 256}], ["ports", 0, "name"], "at most 255 characters"),
    "a NUL": ([{"name": "a\0"}], ["ports", 0, "name"], "NUL"),
    "a name twice": (
        [{"name": "net1"}, {"name": "net2"}, {"name": "net1"}],
        ["ports"],
        "each port must have a name of its own",
    ),
}


@pytest.mark.parametrize("case", REFUSED)
async def test_a_list_that_cannot_be_stored_stores_no_device(lab, case):
    ports, where, words = REFUSED[case]
    template = await lab.dynamic()
    body = lab.machine_body(template["id"], ports=ports)
    resp = await lab.send("POST", "/devices/internal", 422, json=body, headers=INTERNAL)
    (error,) = resp.json()["detail"]
    assert error["loc"] == ["body", *where]
    assert words in error["msg"]
    assert (await _count(Device), await _count(Port)) == (0, 0)


async def test_a_name_that_is_not_valid_text_stores_no_device(lab):
    template = await lab.dynamic()
    body = json.dumps(lab.machine_body(template["id"], "CARD")).replace("CARD", "\\ud800")
    headers = {**INTERNAL, "Content-Type": "application/json"}
    await lab.send("POST", "/devices/internal", 422, content=body, headers=headers)
    assert (await _count(Device), await _count(Port)) == (0, 0)


@pytest.mark.parametrize("first, again", [((), ("a",)), (("a",), ()), (("a", "b"), ("c",))])
async def test_a_create_sent_again_answers_the_device_as_it_is(lab, first, again):
    template = await lab.dynamic()
    request_id = str(uuid.uuid4())
    made = await lab.machine(template["id"], *first, request_id=request_id)
    for name in (None, "another name"):
        fields = {"request_id": request_id, **({"name": name} if name else {})}
        assert await lab.machine(template["id"], *again, **fields) == made
    assert await lab.port_names(made["id"]) == sorted(first)
    assert await _count(Device) == 1


@pytest.mark.parametrize("given", [None, "taken"])
async def test_a_taken_device_name_leaves_no_port_behind(lab, given):
    """A generated name moves on to the next number with the whole list; a given one is
    refused and stores nothing."""
    template = await lab.dynamic()
    reservation = str(uuid.uuid4())
    await lab.machine(template["id"], "a", name=given, reservation_id=reservation)
    body = lab.machine_body(template["id"], "b", "c", name=given, reservation_id=reservation)
    resp = await lab.send("POST", "/devices/internal", json=body, headers=INTERNAL)
    if given:
        assert (resp.status_code, await _count(Port)) == (409, 1)
    else:
        assert resp.json()["name"].endswith("-2")
        assert await lab.port_names(resp.json()["id"]) == ["b", "c"]
        assert await _count(Port) == 3


async def test_a_create_that_fails_after_its_ports_stores_neither(lab):
    template = await lab.dynamic()
    body = lab.machine_body(template["id"], "a")
    failing = AsyncMock(side_effect=RuntimeError("no group"))
    with patch("app.services.inventory_service.add_device_to_no_pool", failing):
        with pytest.raises(RuntimeError):
            await lab.send("POST", "/devices/internal", json=body, headers=INTERNAL)
    assert (await _count(Device), await _count(Port)) == (0, 0)


# --- The port template ------------------------------------------------------------------


async def test_the_ports_are_made_from_the_port_template_the_template_names(lab):
    """Its defaults are filled in. A field it requires with no default is left out: the
    machine exists by now, and its recipe reports a card's name alone."""
    eth = await lab.template("eth", "port", sections=CARD_SECTIONS, exclusive=False)
    template = await lab.dynamic(port_template_id=eth["id"])
    assert template["port_template_id"] == eth["id"]
    made = await lab.machine(template["id"], "a", "b")
    ports = await lab.ports(made["id"])
    assert [p["field_data"] for p in ports] == [{"speed": 10, "pin": "1234"}] * 2
    assert {(p["template_id"], p["template_name"], p["exclusive"]) for p in ports} == {
        (eth["id"], "eth", False)
    }


async def test_an_update_names_another_port_template_and_clears_it(lab):
    eth, fiber = [(await lab.template(n, "port"))["id"] for n in ("eth", "fiber")]
    template = await lab.dynamic(port_template_id=eth)
    path, found = f"/templates/{template['id']}", []
    for body in ({}, {"port_template_id": fiber}, {"name": "renamed"}, {"port_template_id": None}):
        if body:
            await lab.send("PUT", path, 200, json=body)
        made = await lab.machine(template["id"], "a")
        found.append((await lab.ports(made["id"]))[0]["template_id"])
    assert found == [eth, fiber, fiber, CARD]


@pytest.mark.parametrize("way", ["create", "update"])
@pytest.mark.parametrize("names", ["nothing", "a device template", "a dynamic template", "itself"])
async def test_only_a_port_template_can_be_named(lab, way, names):
    stored = await lab.dynamic("stored")
    device = await lab.device("d")
    wanted = {
        "nothing": str(uuid.uuid4()),
        "a device template": device["template_id"],
        "a dynamic template": (await lab.dynamic("other"))["id"],
        "itself": stored["id"],
    }[names]
    if way == "create":
        refs = {key: stored[key] for key in ("driver_id", "hypervisor_id", "sections")}
        body = {"name": "new", "template_type": "dynamic", "port_template_id": wanted, **refs}
        resp = await lab.send("POST", "/templates", 422, json=body)
    else:
        path = f"/templates/{stored['id']}"
        resp = await lab.send("PUT", path, 422, json={"port_template_id": wanted, "vendor": "x"})
        assert (await lab.send("GET", path, 200)).json() == stored
    expected = PORT_TEMPLATE_UNKNOWN_DETAIL if names == "nothing" else NOT_A_PORT_TEMPLATE_DETAIL
    assert resp.json()["detail"] == expected


@pytest.mark.parametrize("kind", ["device", "port"])
async def test_only_a_dynamic_template_names_a_port_template(lab, kind):
    eth = (await lab.template("eth", "port"))["id"]
    words = "port_template_id is only valid on dynamic templates"
    refs = {"driver_id": await lab.driver("Management")} if kind == "device" else {}
    stored = await lab.template("stored", kind, **refs)
    body = {"name": "new", "template_type": kind, "port_template_id": eth, **refs}
    body |= {"sections": stored["sections"], "vendor": "v", "model": "m"}
    resp = await lab.send("POST", "/templates", 422, json=body)
    assert words in resp.json()["detail"][0]["msg"]
    path = f"/templates/{stored['id']}"
    resp = await lab.send("PUT", path, 422, json={"port_template_id": eth})
    assert resp.json()["detail"] == words
    # Null says what is stored already.
    await lab.send("PUT", path, 200, json={"port_template_id": None})


async def test_a_port_template_a_dynamic_template_names_is_not_deleted(lab):
    eth, other = [(await lab.template(n, "port"))["id"] for n in ("eth", "other")]
    template = await lab.dynamic(port_template_id=eth)
    resp = await lab.send("DELETE", f"/templates/{eth}", 409)
    assert resp.json()["detail"] == (
        "Cannot delete template: dynamic templates still name it for their ports"
    )
    await lab.send("DELETE", f"/templates/{other}", 204)
    made = await lab.machine(template["id"], "a")
    await lab.send("PUT", f"/templates/{template['id']}", 200, json={"port_template_id": None})
    resp = await lab.send("DELETE", f"/templates/{eth}", 409)
    assert resp.json()["detail"] == "Cannot delete template: ports still reference it"
    await lab.send("DELETE", f"/devices/{made['id']}/internal", 204, headers=INTERNAL)
    await lab.send("DELETE", f"/templates/{eth}", 204)


async def test_network_card_is_an_ordinary_port_template_that_stays(lab):
    path = f"/templates/{CARD}"
    stored = (await lab.send("GET", path, 200)).json()
    assert (stored["name"], stored["template_type"], stored["created_by"]) == (
        "Network card",
        "port",
        None,
    )
    assert stored["sections"] == [{"name": "Network card", "fields": []}]
    resp = await lab.send("DELETE", path, 409)
    assert resp.json()["detail"] == NETWORK_CARD_DELETE_DETAIL
    await lab.send("PUT", path, 200, json={"name": "vNIC", "sections": CARD_SECTIONS})
    await ensure_network_card_template(SessionLocal)
    assert await _count(DeviceTemplate) == 1
    made = await lab.machine((await lab.dynamic())["id"], "a")
    (port,) = await lab.ports(made["id"])
    assert (port["template_name"], port["field_data"]["speed"]) == ("vNIC", 10)


async def test_startup_leaves_a_taken_name_to_its_template(lab):
    async with SessionLocal() as db:
        await db.execute(delete(DeviceTemplate))
        await db.commit()
    await lab.template("Network card", "port")
    await lab.device("d")
    await lab.template("Network card (2)", "device", driver_id=await lab.driver("Management"))
    for _ in range(2):
        await ensure_network_card_template(SessionLocal)
        async with SessionLocal() as db:
            assert (await db.get(DeviceTemplate, NETWORK_CARD_TEMPLATE_ID)).name == (
                "Network card (3)"
            )
    assert await _count(DeviceTemplate) == 4


async def test_a_card_with_no_port_template_stored_is_asked_for_again(lab):
    """A 503, which execution tries again, and no device without the ports it was given."""
    template = await lab.dynamic()
    async with SessionLocal() as db:
        await db.execute(
            delete(DeviceTemplate).where(DeviceTemplate.id == NETWORK_CARD_TEMPLATE_ID)
        )
        await db.commit()
    body = lab.machine_body(template["id"], "a")
    resp = await lab.send("POST", "/devices/internal", 503, json=body, headers=INTERNAL)
    assert resp.json()["detail"] == NETWORK_CARD_MISSING_DETAIL
    assert await _count(Device) == 0
    assert (await lab.machine(template["id"]))["port_count"] == 0


async def test_an_error_at_startup_that_is_no_taken_name_is_not_swallowed(lab):
    from sqlalchemy.exc import IntegrityError

    async with SessionLocal() as db:
        await db.execute(delete(DeviceTemplate))
        await db.commit()
    with patch.object(network_card, "sqlstate_of", lambda exc: "23502"):
        await lab.template("Network card", "port")
        with pytest.raises(IntegrityError):
            await ensure_network_card_template(SessionLocal)


# --- Nobody else changes them -----------------------------------------------------------


async def _with_one_port(lab, kind: str) -> tuple[str, dict]:
    """A device of the kind and a port it has."""
    if kind == "cards":
        made = await lab.machine((await lab.dynamic())["id"], "x")
        return made["id"], (await lab.ports(made["id"]))[0]
    if kind == "no cards":
        device_id = (await lab.machine((await lab.dynamic())["id"]))["id"]
    else:
        device_id = (await lab.device("d", "Management"))["id"]
    body = {"name": "x", "template_id": CARD}
    return device_id, (await lab.send("POST", f"/devices/{device_id}/ports", 201, json=body)).json()


WRITES = {
    "add": ("POST", "/devices/{device}/ports", {"name": "y", "template_id": CARD}, 201, True),
    "add many": (
        "POST",
        "/devices/{device}/ports/bulk",
        {"name_prefix": "y", "starting_index": 0, "instances": 2, "template_id": CARD},
        201,
        True,
    ),
    "rename": ("PUT", "/ports/{port}", {"name": "y"}, 200, True),
    "save under its name": ("PUT", "/ports/{port}", {"name": "x", "field_data": {}}, 200, False),
    "edit its fields": ("PUT", "/ports/{port}", {"field_data": {}}, 200, False),
    "delete": ("DELETE", "/ports/{port}", None, 204, True),
}


@pytest.mark.parametrize("kind", ["cards", "no cards", "hand-registered"])
@pytest.mark.parametrize("write", WRITES)
async def test_reported_cards_stay_as_reported(lab, kind, write):
    """Refused for an instance stored with its cards, before cabling is asked; as always for
    one whose recipe reported none, and for any other device."""
    device_id, port = await _with_one_port(lab, kind)
    method, path, body, done, changes_the_cards = WRITES[write]
    uncabled = AsyncMock()
    with patch("app.services.port_service.assert_port_uncabled", uncabled):
        resp = await lab.send(
            method,
            path.format(device=device_id, port=port["id"]),
            **({"json": body} if body else {}),
        )
    if kind == "cards" and changes_the_cards:
        assert (resp.status_code, resp.json()) == (409, {"detail": REPORTED_PORTS_DETAIL})
        assert await lab.ports(device_id) == [port]
        uncabled.assert_not_awaited()
    else:
        assert resp.status_code == done, resp.text
        assert uncabled.await_count == (write in ("rename", "delete"))


async def test_a_deleted_instance_takes_its_ports_along(lab):
    template = await lab.dynamic()
    gone, kept = [await lab.machine(template["id"], "a", "b") for _ in range(2)]
    await lab.send("DELETE", f"/devices/{gone['id']}/internal", 204, headers=INTERNAL)
    assert await lab.ports(gone["id"]) == []
    assert await lab.port_names(kept["id"]) == ["a", "b"]
    assert await _count(Port) == 2


# --- Every answer and every reader ------------------------------------------------------


async def test_every_answer_of_a_device_counts_an_instances_ports(lab):
    """`port_count` on each route that answers a device: the number for an instance, null
    for any other device, whatever ports it has."""
    template = await lab.dynamic()
    wanted = {}
    for cards in ((), ("a",), ("a", "b", "c")):
        made = await lab.machine(template["id"], *cards)
        wanted[made["id"]] = len(cards)
    by_hand = next(iter(wanted))
    eth = (await lab.template("eth", "port"))["id"]
    await lab.send("POST", f"/devices/{by_hand}/ports", 201, json={"name": "h", "template_id": eth})
    wanted[by_hand] = 1
    other = await lab.device("other", "Management")
    assert other["port_count"] is None
    await lab.send(
        "POST", f"/devices/{other['id']}/ports", 201, json={"name": "h", "template_id": eth}
    )
    wanted[other["id"]] = None

    def counts(items):
        return {item["id"]: item["port_count"] for item in items}

    async def read_all(everything: bool = True):
        listed = (await lab.send("GET", "/devices", 200)).json()["items"]
        batch = await lab.send("POST", "/devices/batch", 200, json={"device_ids": list(wanted)})
        assert counts(batch.json()["items"]) == wanted
        if everything:
            assert counts(listed) == wanted
        for device_id, number in wanted.items():
            read = (await lab.send("GET", f"/devices/{device_id}", 200)).json()
            assert read["port_count"] == number

    await read_all()
    for device_id, number in wanted.items():
        path = f"/devices/{device_id}"
        for answer in (
            await lab.send("GET", f"{path}/internal", 200, headers=INTERNAL),
            await lab.send("PUT", path, 200, json={"field_data": {}}),
            await lab.send(
                "POST", f"{path}/status", 200, json={"status": "OFFLINE"}, headers=INTERNAL
            ),
        ):
            assert answer.json()["port_count"] == number
    # A user who may see them reads the same numbers.
    lab.caller = dict(USER)
    visible = AsyncMock(return_value={uuid.UUID(i) for i in wanted})
    with patch("app.routers.devices._resolve_visible_device_ids", visible):
        await read_all(everything=False)


async def test_a_read_of_other_devices_looks_at_no_port():
    """The count is asked for an instance alone, in the statement itself."""
    sql = " ".join(str(select(Device)).split())
    assert "CASE WHEN (devices.request_id IS NOT NULL) THEN (SELECT count(ports.id)" in sql


async def test_a_card_is_seen_and_masked_like_any_port(lab):
    """A user reads an instance's cards exactly when they see the instance (INV-VIS-9), with
    the masks of any port; anybody else gets the answer of a device that is not there."""
    eth = await lab.template("eth", "port", sections=CARD_SECTIONS)
    template = await lab.dynamic(port_template_id=eth["id"])
    mine, theirs = [await lab.machine(template["id"], "a") for _ in range(2)]
    (my_port,), (their_port,) = [await lab.ports(m["id"]) for m in (mine, theirs)]
    lab.caller = dict(USER)
    groups = AsyncMock(return_value=[])
    held = AsyncMock(return_value={uuid.UUID(mine["id"])})
    with (
        patch.object(device_visibility.auth_groups, "fetch_user_group_ids", groups),
        patch.object(device_visibility, "_fetch_held_device_ids", held),
    ):
        (listed,) = await lab.ports(mine["id"])
        alone = (await lab.send("GET", f"/ports/{my_port['id']}", 200)).json()
        for path in (f"/devices/{theirs['id']}/ports", f"/ports/{their_port['id']}"):
            await lab.send("GET", path, 404)
    assert listed == alone
    assert listed["field_data"] == {"speed": 10, "pin": REDACTED_VALUE}
    assert {**listed, "field_data": None} == {**my_port, "field_data": None}


async def test_a_card_has_every_key_any_other_port_has(lab):
    made = await lab.machine((await lab.dynamic())["id"], "a")
    (card,) = await lab.ports(made["id"])
    device = await lab.device("d", "Management")
    body = {"name": "a", "template_id": CARD}
    hand = (await lab.send("POST", f"/devices/{device['id']}/ports", 201, json=body)).json()
    apart = ("id", "device_id", "created_at", "updated_at")
    assert {k: v for k, v in card.items() if k not in apart} == {
        k: v for k, v in hand.items() if k not in apart
    }
