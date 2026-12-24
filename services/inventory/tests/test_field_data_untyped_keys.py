"""Stored field values whose key the template does not define (INV-RED-1, INV-RED-4).

Inventory does not rewrite stored devices or ports when a template changes, so a row's
`field_data` can hold a key its template no longer defines: the field was renamed,
re-cased, removed, or retyped, or the key was never a field. A non-admin read masks
every stored value `herd_common.field_masking.keys_treated_as_password` names: a key
the template defines as `password`, and a key the template does not define as a field
of another type. On a dynamic template's instance device an undefined key is the
recipe's returned instance attribute and is returned as stored (`docs/DRIVERS.md`,
"Credentials in returned field_data"), unless it equals a password field's key in
another case. A dynamic template's password field cannot be removed, renamed, or
retyped while instances exist (INV-TPL-31), so an instance holds a former password
field's key only in a row stored before that rule.

The matrix holds every read a non-admin has (the device list, the batch, the single
device, the port list, the single port) against every key history, for a device, a
port, and a dynamic instance, and compares each value with what the rule on main (a
mask over the template's `password` keys only) returned: nothing main masked is shown,
every key the template does not define is masked, and a key the template defines as
a field of another type is returned exactly as stored. Admin and internal reads stay
in clear (INV-RED-3).

The same file pins how an update treats such a key (INV-FIELD-1, INV-FIELD-9): it may
carry it with the value the row already stores, as a client's JSON round trip sends it
back, keeping the stored value; leaving it out removes it; any other value is refused
as an unknown field.
"""

import json
import math
import re
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device, DeviceStatus
from app.models.device_group import DeviceGroup, DeviceGroupDevice, DeviceGroupPermission
from app.models.driver_package import DriverPackage
from app.models.port import Port
from app.models.template import DeviceTemplate
from app.services import field_redaction
from fastapi.routing import iter_route_contexts
from herd_common.enums import TopologyType
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
Session = async_sessionmaker(engine, expire_on_commit=False)

USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000bb")
USER_GROUP = uuid.uuid4()
GROUPS = "app.services.auth_groups.fetch_user_group_ids"
INTERNAL_TOKEN = "internal-test-token"
MASK = field_redaction.REDACTED_VALUE

# The template as it is now, after the edits each key's history names.
NOW_SECTIONS = [
    {
        "name": "Access",
        "fields": [
            {"key": "admin_password", "label": "Admin password", "type": "password"},
            {"key": "host", "label": "Host", "type": "string"},
            {"key": "secret", "label": "Secret", "type": "password"},
            {"key": "retyped", "label": "Retyped", "type": "string"},
            {"key": "count", "label": "Count", "type": "number"},
            {"key": "on", "label": "On", "type": "boolean"},
        ],
    }
]
DYNAMIC_SECTIONS = [
    {
        "name": "Instance",
        "fields": [
            {"key": "root_password", "label": "Root password", "type": "password"},
            {"key": "image_name", "label": "Image", "type": "string"},
        ],
    }
]

# key: (history, stored value, masked on a device or port template)
DEVICE_KEYS = {
    "admin_password": ("current password field", "v-admin", True),
    "host": ("current text field", "v-host", False),
    "count": ("current number field", 7, False),
    "on": ("current boolean field", True, False),
    "retyped": ("retyped from password to text", "v-retyped", False),
    "password": ("renamed away (password to admin_password)", "v-renamed", True),
    "Secret": ("re-cased (Secret to secret)", "v-recased", True),
    "legacy": ("removed from the template", "v-removed", True),
    "never_typed": ("never in any template", "v-never", True),
    "listed": ("never in any template, a list value", ["v-list"], True),
    "flag": ("never in any template, a boolean value", True, True),
    "counted": ("never in any template, an integer value", 1, True),
    "blank": ("never in any template, empty", "", False),
}
# key: (history, stored value, masked on a dynamic instance)
DYNAMIC_KEYS = {
    "root_password": ("current password field", "v-root", True),
    "image_name": ("current text field", "v-image", False),
    "Root_Password": ("re-cased (Root_Password to root_password)", "v-root-recased", True),
    "mgmt_address": ("a recipe's returned attribute", "10.9.9.9", False),
    # A password field renamed away while instances exist is refused (INV-TPL-31), so
    # on an instance such a key is a row stored before that rule; the read rule for it
    # is a recipe attribute's.
    "root_pw": ("a row stored before INV-TPL-31 (renamed away)", "v-root-renamed", False),
}


def _stored(keys: dict) -> dict:
    return {key: value for key, (_, value, _) in keys.items()}


def _expected(keys: dict) -> dict:
    return {key: (MASK if masked else value) for key, (_, value, masked) in keys.items()}


def _main_rule(sections: list, stored: dict) -> dict:
    """What a non-admin read returned on main: only the template's `password` keys
    masked, exactly as spelled."""
    password_keys = {f["key"] for s in sections for f in s["fields"] if f.get("type") == "password"}
    return {k: (MASK if k in password_keys and v else v) for k, v in stored.items()}


async def _override_get_db():
    async with Session() as session:
        yield session


def _user():
    return {"sub": str(USER_ID), "username": "u", "role": "user"}


def _admin():
    return {"sub": str(uuid.uuid4()), "username": "a", "role": "admin"}


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(autouse=True)
def internal_token(monkeypatch):
    monkeypatch.setattr("app.routers.devices.settings.internal_api_token", INTERNAL_TOKEN)
    monkeypatch.setattr(
        "app.services.device_visibility.settings.internal_api_token", INTERNAL_TOKEN
    )


async def _client(payload) -> AsyncClient:
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = payload
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer user-jwt"},
    )


async def _seed() -> dict:
    """A device of a Management device template, a port of a port template on it, and
    a dynamic instance device, all three rows holding every key of their history
    table, in one device group granted to the user's group."""
    ids = {
        k: uuid.uuid4()
        for k in ("drv", "tpl", "port_tpl", "dyn_tpl", "dev", "port", "inst", "group")
    }
    group = ids["group"]
    rows = [
        DriverPackage(
            id=ids["drv"],
            name="mgmt",
            connection_type="Management",
            filename="d.zip",
            storage_key="k",
            size_bytes=1,
            sha256="0" * 64,
            uploaded_by="t",
        ),
        DeviceTemplate(
            id=ids["tpl"],
            name="device tpl",
            template_type="device",
            driver_id=ids["drv"],
            sections=NOW_SECTIONS,
        ),
        DeviceTemplate(
            id=ids["port_tpl"], name="port tpl", template_type="port", sections=NOW_SECTIONS
        ),
        DeviceTemplate(
            id=ids["dyn_tpl"],
            name="dynamic tpl",
            template_type="dynamic",
            sections=DYNAMIC_SECTIONS,
        ),
        Device(
            id=ids["dev"],
            name="dev",
            template_id=ids["tpl"],
            topology_type=TopologyType.PHYSICAL,
            status=DeviceStatus.AVAILABLE,
            field_data=_stored(DEVICE_KEYS),
        ),
        Port(
            id=ids["port"],
            name="eth0",
            device_id=ids["dev"],
            template_id=ids["port_tpl"],
            field_data=_stored(DEVICE_KEYS),
        ),
        Device(
            id=ids["inst"],
            name="inst",
            template_id=ids["dyn_tpl"],
            topology_type=TopologyType.CLOUD,
            status=DeviceStatus.RESERVED,
            field_data=_stored(DYNAMIC_KEYS),
            request_id=uuid.uuid4(),
        ),
        DeviceGroup(id=group, name="granted"),
        DeviceGroupDevice(device_group_id=group, device_id=ids["dev"]),
        DeviceGroupDevice(device_group_id=group, device_id=ids["inst"]),
        DeviceGroupPermission(device_group_id=group, user_group_id=USER_GROUP),
    ]
    async with Session() as s:
        for row in rows:
            s.add(row)
            await s.flush()
        await s.commit()
    return ids


# The routes `_reads` drives, as (method, path template); test_field_data_read_guard.py
# holds every route a non-admin may call that answers field_data to this set.
NON_ADMIN_READS = {
    ("GET", "/devices"),
    ("POST", "/devices/batch"),
    ("GET", "/devices/{device_id}"),
    ("GET", "/devices/{device_id}/ports"),
    ("GET", "/ports/{port_id}"),
}


def _route_of(request) -> tuple[str, str]:
    """The (method, path template) of the app's route that answers `request`."""
    found = {
        (request.method, context.path)
        for context in iter_route_contexts(app.routes)
        if request.method in (context.methods or ())
        and re.fullmatch(re.sub(r"\{[^}]+\}", "[^/]+", context.path), request.url.path)
    }
    assert len(found) == 1, (request.method, request.url.path, found)
    return found.pop()


async def _reads(ac: AsyncClient, ids: dict, driven: set | None = None) -> dict:
    """Every device and port read of a non-admin: read name to row name to field_data.
    `driven` collects the route of each request made."""
    listed = await ac.get("/devices")
    batch = await ac.post(
        "/devices/batch", json={"device_ids": [str(ids["dev"]), str(ids["inst"])]}
    )
    port_list = await ac.get(f"/devices/{ids['dev']}/ports")
    port = await ac.get(f"/ports/{ids['port']}")
    for resp in (listed, batch, port_list, port):
        assert resp.status_code == 200, resp.text
        if driven is not None:
            driven.add(_route_of(resp.request))
    out = {
        "list": {d["name"]: d["field_data"] for d in listed.json()["items"]},
        "batch": {d["name"]: d["field_data"] for d in batch.json()["items"]},
        "port list": {p["name"]: p["field_data"] for p in port_list.json()},
        "port": {port.json()["name"]: port.json()["field_data"]},
        "single": {},
    }
    for key in ("dev", "inst"):
        single = await ac.get(f"/devices/{ids[key]}")
        assert single.status_code == 200, single.text
        if driven is not None:
            driven.add(_route_of(single.request))
        out["single"][single.json()["name"]] = single.json()["field_data"]
    return out


async def _user_reads(ids: dict, driven: set | None = None) -> dict:
    try:
        with patch(GROUPS, new=AsyncMock(return_value=[USER_GROUP])):
            async with await _client(_user) as ac:
                return await _reads(ac, ids, driven)
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_the_matrix_drives_each_route_it_names():
    """`NON_ADMIN_READS` is what `_reads` actually requests, by the routes that answered."""
    ids = await _seed()
    driven: set = set()
    await _user_reads(ids, driven)
    assert driven == NON_ADMIN_READS


# The rows each read answers, with their history table and template sections. The
# non-admin device list holds only Management devices, so not the dynamic instance.
_ROWS = {
    "list": {"dev": (DEVICE_KEYS, NOW_SECTIONS)},
    "batch": {"dev": (DEVICE_KEYS, NOW_SECTIONS), "inst": (DYNAMIC_KEYS, DYNAMIC_SECTIONS)},
    "single": {"dev": (DEVICE_KEYS, NOW_SECTIONS), "inst": (DYNAMIC_KEYS, DYNAMIC_SECTIONS)},
    "port list": {"eth0": (DEVICE_KEYS, NOW_SECTIONS)},
    "port": {"eth0": (DEVICE_KEYS, NOW_SECTIONS)},
}


@pytest.mark.asyncio
async def test_every_non_admin_read_masks_each_stored_key_the_template_does_not_type():
    ids = await _seed()
    reads = await _user_reads(ids)
    assert reads == {
        read: {row: _expected(keys) for row, (keys, _) in rows.items()}
        for read, rows in _ROWS.items()
    }


@pytest.mark.asyncio
async def test_against_main_every_read_only_adds_masking_and_keeps_typed_fields():
    """The before-and-after matrix: per read, row, and key, a value main masked is
    masked, a key the template does not define (outside a dynamic instance's recipe
    attributes) is masked, and a key the template defines as another type is returned
    exactly as stored."""
    ids = await _seed()
    reads = await _user_reads(ids)
    problems = []
    cells = 0
    for read, rows in _ROWS.items():
        for row, (keys, sections) in rows.items():
            stored = _stored(keys)
            main = _main_rule(sections, stored)
            defined = {f["key"]: f["type"] for s in sections for f in s["fields"]}
            for key, (history, value, _) in keys.items():
                cells += 1
                now = reads[read][row][key]
                where = f"{read}/{row}/{key} ({history})"
                if main[key] == MASK and now != MASK:
                    problems.append(f"{where}: main masked it, now {now!r}")
                if key in defined and defined[key] != "password" and now != value:
                    problems.append(f"{where}: a typed field changed to {now!r}")
                if key not in defined and value and row != "inst" and now != MASK:
                    problems.append(f"{where}: an untyped key is shown")
    assert cells == 5 * len(DEVICE_KEYS) + 2 * len(DYNAMIC_KEYS)
    assert problems == [], problems


@pytest.mark.asyncio
async def test_admin_and_internal_reads_return_every_stored_value_in_clear():
    ids = await _seed()
    try:
        async with await _client(_admin) as ac:
            admin = await _reads(ac, ids)
            internal = {}
            for key in ("dev", "inst"):
                resp = await ac.get(
                    f"/devices/{ids[key]}/internal", headers={"X-Internal-Token": INTERNAL_TOKEN}
                )
                assert resp.status_code == 200, resp.text
                internal[resp.json()["name"]] = resp.json()["field_data"]
    finally:
        app.dependency_overrides.clear()
    assert admin["single"] == {"dev": _stored(DEVICE_KEYS), "inst": _stored(DYNAMIC_KEYS)}
    assert admin["port"] == {"eth0": _stored(DEVICE_KEYS)}
    assert internal == {"dev": _stored(DEVICE_KEYS), "inst": _stored(DYNAMIC_KEYS)}


def test_a_row_with_no_template_is_answered_with_no_value():
    """INV-RED-6: with no template nothing says which key is a password field's."""
    assert field_redaction.redact_row_field_data(None, {"a": "x", "b": "", "c": None}) == (
        {},
        True,
    )
    assert field_redaction.redact_row_field_data(None, None) == ({}, False)


@pytest.mark.asyncio
async def test_a_template_rename_through_the_api_masks_the_value_left_under_the_old_key():
    """The whole path: a device stores a password field's value, an admin renames the
    field, and the non-admin read of the device masks the value its row still holds
    under the old key, while the admin read returns it."""
    ids = await _seed()
    try:
        async with await _client(_admin) as ac:
            tpl = await ac.post(
                "/templates",
                json={
                    "name": "renamed tpl",
                    "vendor": "V",
                    "model": "M",
                    "driver_id": str(ids["drv"]),
                    "sections": [
                        {
                            "name": "S",
                            "fields": [
                                {"key": "password", "label": "P", "type": "password"},
                                {"key": "host", "label": "H", "type": "string"},
                            ],
                        }
                    ],
                },
            )
            assert tpl.status_code == 201, tpl.text
            dev = await ac.post(
                "/devices",
                json={
                    "name": "renamed-dev",
                    "template_id": tpl.json()["id"],
                    "topology_type": "PHYSICAL",
                    "field_data": {"password": "kept-value", "host": "h1"},
                },
            )
            assert dev.status_code == 201, dev.text
            renamed = await ac.put(
                f"/templates/{tpl.json()['id']}",
                json={
                    "sections": [
                        {
                            "name": "S",
                            "fields": [
                                {"key": "admin_password", "label": "P", "type": "password"},
                                {"key": "host", "label": "H", "type": "string"},
                            ],
                        }
                    ]
                },
            )
            assert renamed.status_code == 200, renamed.text
            admin_read = await ac.get(f"/devices/{dev.json()['id']}")
    finally:
        app.dependency_overrides.clear()
    assert admin_read.json()["field_data"] == {"password": "kept-value", "host": "h1"}
    async with Session() as s:
        s.add(
            DeviceGroupDevice(device_group_id=ids["group"], device_id=uuid.UUID(dev.json()["id"]))
        )
        await s.commit()
    with patch(GROUPS, new=AsyncMock(return_value=[USER_GROUP])):
        try:
            async with await _client(_user) as ac:
                user_read = await ac.get(f"/devices/{dev.json()['id']}")
        finally:
            app.dependency_overrides.clear()
    assert user_read.status_code == 200, user_read.text
    assert user_read.json()["field_data"] == {"password": MASK, "host": "h1"}


# --- an update and a stored key the template does not define (INV-FIELD-1) ---


@pytest.mark.asyncio
@pytest.mark.parametrize("row", ["device", "port"])
async def test_an_update_keeps_an_untyped_key_sent_back_unchanged_and_drops_one_left_out(row):
    """Sending the row's field_data back with one typed value changed keeps every
    untyped key as stored (the device page's Save sends the whole object); leaving
    keys out removes them."""
    ids = await _seed()
    url = f"/devices/{ids['dev']}" if row == "device" else f"/ports/{ids['port']}"
    stored = _stored(DEVICE_KEYS)
    try:
        async with await _client(_admin) as ac:
            kept = await ac.put(url, json={"field_data": {**stored, "host": "v-host-2"}})
            assert kept.status_code == 200, kept.text
            assert kept.json()["field_data"] == {**stored, "host": "v-host-2"}
            without = {k: v for k, v in stored.items() if k not in ("password", "listed")}
            dropped = await ac.put(url, json={"field_data": without})
            assert dropped.status_code == 200, dropped.text
            assert dropped.json()["field_data"] == without
            reread = await ac.get(url)
    finally:
        app.dependency_overrides.clear()
    assert reread.json()["field_data"] == without


@pytest.mark.asyncio
@pytest.mark.parametrize("row", ["device", "port"])
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("password", "another-value"),
        ("listed", "v-list"),
        ("listed", ["v-list", "x"]),
        ("blank", None),
        ("flag", 1),
        ("counted", 1.5),
        ("counted", True),
        ("new_key", "v"),
        ("PASSWORD", "v-renamed"),
    ],
)
async def test_an_update_that_changes_or_adds_an_untyped_key_is_refused(row, key, value):
    """An untyped key may only come back with the value the row stores under it
    (INV-FIELD-9: a list is not its one string, an empty string is not null, a stored
    `true` is not `1`, a stored `1` is neither `1.5` nor `true`, a key in another case
    is another key); otherwise the update is the unknown-field 422 and nothing is
    written."""
    ids = await _seed()
    url = f"/devices/{ids['dev']}" if row == "device" else f"/ports/{ids['port']}"
    stored = _stored(DEVICE_KEYS)
    try:
        async with await _client(_admin) as ac:
            resp = await ac.put(url, json={"field_data": {**stored, key: value}})
            reread = await ac.get(url)
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": f"Unknown fields: {key}"}
    assert reread.json()["field_data"] == stored


# --- "the value the row stores", as a client sends it back (INV-FIELD-9, issue #1859) ---


def _as_a_browser_sends(value):
    """`value` answered as JSON, read by a browser's `JSON.parse`, written again by
    `JSON.stringify`, and read by the server. Every number becomes an IEEE double: an
    integer past 2**53 rounds to the nearest one, and one past the double range reads
    as Infinity, which `JSON.stringify` writes as null. A double with no fractional
    part below 1e21 is written in integer form (`8.0` comes back as `8`), a larger one
    in exponent form, which the server reads as a float. Strings, booleans, null, and
    the shape of objects and lists come back as they were.

    `JSON.stringify` writes a whole double below 1e21 as the SHORTEST digits that read
    back as that double, padded with zeros, not the double's exact value: 2**63 - 1
    reads as 2**63 and comes back as 9223372036854776000. Python's `repr` of a float is
    that same shortest round-trip form, so the integer written is
    `int(Decimal(repr(number)))`. `test_the_browser_emulation_matches_node` pins this
    against what Node 22 wrote."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except OverflowError:
            return None
        if not math.isfinite(number):
            return None
        if number.is_integer() and abs(number) < 1e21:
            return int(Decimal(repr(number)))
        return number
    if isinstance(value, dict):
        return {key: _as_a_browser_sends(item) for key, item in value.items()}
    return [_as_a_browser_sends(item) for item in value]


# Every kind of JSON value a row can store, the numbers in each form a browser changes.
ROUND_TRIP_VALUES = {
    "whole float": 8.0,
    "negative whole float": -3.0,
    "zero float": 0.0,
    "negative zero float": -0.0,
    "float written with an exponent": 1e2,
    "whole float at 1e21, written with an exponent by a browser": 1e21,
    "fraction": 2.5,
    "fraction a browser writes with an exponent": 1e-7,
    "fraction with every digit a double holds": 0.1 + 0.2,
    "integer": 7,
    "integer past 2**53, no double holds it": 2**53 + 1,
    "negative integer past 2**53": -(2**53 + 3),
    "int64 maximum, sent back in a double's shortest digits": 2**63 - 1,
    "int64 minimum, sent back in a double's shortest digits": -(2**63),
    "integer a double holds, sent back in shorter digits": 2**60,
    "whole float past 2**53, sent back in shorter digits": float(2**60),
    "true": True,
    "false": False,
    "null": None,
    "string spelling a float": "8.0",
    "empty string": "",
    "empty object": {},
    "empty list": [],
    "list of mixed scalars": [8.0, 1, True, None, "a", 2.5],
    "nested": {"cpu": {"cores": 8.0, "ratio": 2.0}, "sizes": [1.0, 2.5, {"x": 3.0}]},
}


# (JSON text inventory answers, the text `JSON.stringify(JSON.parse(text))` gives back),
# as Node 22 wrote them. A browser's engine follows the same ECMAScript algorithm.
NODE_ROUND_TRIPS = [
    ("9223372036854775807", "9223372036854776000"),
    ("-9223372036854775808", "-9223372036854776000"),
    ("1152921504606846976", "1152921504606847000"),
    ("1152921504606846976.0", "1152921504606847000"),
    ("9007199254740992", "9007199254740992"),
    ("9007199254740993", "9007199254740992"),
    ("999999999999999999999", "1e+21"),
    ("100000000000000000000", "100000000000000000000"),
    ("1e21", "1e+21"),
    ("1e22", "1e+22"),
    ("123456789012345678901234567890", "1.2345678901234568e+29"),
    ("-0", "0"),
    ("-0.0", "0"),
    ("8.0", "8"),
    ("1e2", "100"),
    ("1e-7", "1e-7"),
    ("0.1", "0.1"),
    ("0.30000000000000004", "0.30000000000000004"),
    ("1e400", "null"),
    ("1" + "0" * 400, "null"),
]


@pytest.mark.parametrize(("answered", "node_sent"), NODE_ROUND_TRIPS)
def test_the_browser_emulation_matches_node(answered, node_sent):
    """The emulation gives, for each answered text, the value inventory reads from what
    Node sent back: the same Python type and the same value (`-0.0` and `0.0` told apart
    by `repr`). Python reads `1e400` as Infinity and the 401-digit text as an integer
    no double holds; a browser reads both as Infinity and sends null."""
    emulated = _as_a_browser_sends(json.loads(answered))
    expected = json.loads(node_sent)
    assert (type(emulated), repr(emulated)) == (type(expected), repr(expected))


def test_the_browser_emulation_changes_what_a_browser_changes():
    """The table's emulation is right about the cases the comparison must absorb."""
    assert json.dumps(_as_a_browser_sends({"a": 8.0, "b": [2.0, {"c": 1e2}]})) == (
        '{"a": 8, "b": [2, {"c": 100}]}'
    )
    assert _as_a_browser_sends(2**53 + 1) == 2**53
    assert _as_a_browser_sends(10**400) is None
    assert type(_as_a_browser_sends(1e21)) is float
    assert _as_a_browser_sends(True) is True


@pytest.mark.parametrize("name", list(ROUND_TRIP_VALUES))
def test_a_kept_value_is_the_same_as_each_form_a_client_sends_back(name):
    """A stored value is the same as itself, as Python's JSON round trip gives it, and
    as a browser's gives it, whatever the nesting."""
    from app.services.inventory_service import _same_json

    stored = ROUND_TRIP_VALUES[name]
    for sent in (stored, json.loads(json.dumps(stored)), _as_a_browser_sends(stored)):
        assert _same_json(stored, sent) is True, (stored, sent)
        assert _same_json({"k": [stored]}, {"k": [sent]}) is True, (stored, sent)


@pytest.mark.parametrize(
    ("stored", "sent"),
    [
        (8, 8.0),
        (100, 1e2),
        (2.0, 2),
        (2**53 + 1, 2**53 + 1),
        (2**53 + 1, float(2**53)),
        (2**53 + 1, 2**53),
        # The integer a browser writes for the nearest double, in its shortest digits.
        (2**63 - 1, 9223372036854776000),
        (-(2**63), -9223372036854776000),
        (2**60, 1152921504606847000),
        (float(2**60), 1152921504606847000),
        # The nearest double, as a float or as the integer of its exact value.
        (2**63 - 1, float(2**63)),
        (2**63 - 1, 2**63),
        (10**400, 10**400),
        ({"a": 1, "b": 2}, {"b": 2, "a": 1}),
    ],
)
def test_numbers_compare_by_value(stored, sent):
    """An integer and a float of equal value are the same number, in either place; a
    stored number is also the double nearest it, as a float or as the integer of its
    exact value, and the integer a browser writes for that double in its shortest
    digits; key order is not part of an object."""
    from app.services.inventory_service import _same_json

    assert _same_json(stored, sent) is True


@pytest.mark.parametrize(
    ("stored", "sent"),
    [
        (8.0, 8.5),
        (8.0, 9),
        (8, -8),
        (0.1 + 0.2, 0.3),
        (1, True),
        (True, 1),
        (1.0, True),
        (0, False),
        (False, 0),
        (False, None),
        (True, False),
        (8, "8"),
        ("8.0", 8.0),
        (None, 0),
        (0, None),
        ("", None),
        (None, ""),
        ("a", "A"),
        (["a"], "a"),
        ("a", ["a"]),
        ({}, []),
        ([], {}),
        ([1.0, 2.0], [2, 1]),
        ([1], [1, 1]),
        ([1, 1], [1]),
        ({"a": 1.0}, {"a": 1, "b": 1}),
        ({"a": 1, "b": 1}, {"a": 1.0}),
        ({"a": 1}, {"A": 1}),
        ({"a": {"b": 2.0}}, {"a": {"b": 3}}),
        ({"a": 1, "b": 2.0}, {"a": 1, "b": 3}),
        ({"a": {"b": True}}, {"a": {"b": 1}}),
        ({"a": [{"b": 2.0}]}, {"a": [{"b": 2, "c": None}]}),
        # A different integer past 2**53 than the stored one, and not its nearest
        # double: another number.
        (2**53, 2**53 + 1),
        (2**53 + 1, 2**53 + 2),
        # Neighbours of a stored value's own round trips are other numbers, even where a
        # double cannot tell them apart: one off the browser's digits either way, and
        # the shortest digits of the next double up or down (a different double).
        (2**63 - 1, 9223372036854775999),
        (2**63 - 1, 9223372036854776001),
        (2**63 - 1, 9223372036854778000),
        (2**63 - 1, 9223372036854775000),
        (2**60, 1152921504606847200),
        (float(2**60), 1152921504606847001),
        (float(2**60), 1152921504606846999),
        # Branch (iii) is for a whole double below 1e21 only: a fraction's digits cut to
        # an integer are another number, and past 1e21 a browser writes an exponent
        # form (a float), never these integer digits.
        (0.1, 0),
        (2.5, 2),
        (123456789012345678901234567890, 123456789012345680000000000000),
        # No double holds 10**400: a browser sends null for it, which is not the
        # stored number, and nor is any other number.
        (10**400, _as_a_browser_sends(10**400)),
        (10**400, 10**400 + 1),
        (10**400, 1e308),
    ],
)
def test_any_other_value_is_not_the_same(stored, sent):
    """Another number (a neighbour of a big integer's round trips included), a boolean
    against a number either way, a number against its string, another type, another
    list order or length, and an object with a key missing, added, or changed at any
    depth or in any position are all another value."""
    from app.services.inventory_service import _same_json

    assert _same_json(stored, sent) is False


def test_a_kept_key_keeps_the_stored_value_not_the_sent_spelling():
    """The value written for a kept key is the stored one, so a save never changes its
    stored form (`8.0` stays `8.0` when `8` comes back)."""
    from app.services.inventory_service import validate_field_data

    template = DeviceTemplate(template_type="device", sections=NOW_SECTIONS)
    stored = {"host": "h", "cores": 8.0, "shape": {"ratio": 2.0}}
    sent = {"host": "h2", "cores": 8, "shape": {"ratio": 2}}
    validate_field_data(template, sent, stored=stored)
    assert json.dumps(sent, sort_keys=True) == (
        '{"cores": 8.0, "host": "h2", "shape": {"ratio": 2.0}}'
    )


async def _store_untyped(ids: dict, row: str, field_data: dict) -> None:
    """Write `field_data` straight into the seeded device or port row."""
    async with Session() as s:
        model, key = (Device, "dev") if row == "device" else (Port, "port")
        stored = await s.get(model, ids[key])
        stored.field_data = field_data
        await s.commit()


def _typed(value):
    """`value` with each number paired with its type and `repr`, so a plain parse tells
    `8` from `8.0` whatever spacing the column's JSON text uses."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return (type(value).__name__, repr(value))
    if isinstance(value, dict):
        return {key: _typed(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_typed(item) for item in value]
    return value


async def _stored_text(row: str) -> str:
    """The seeded row's field_data column as the database holds it."""
    table, name = ("devices", "dev") if row == "device" else ("ports", "eth0")
    async with Session() as s:
        result = await s.execute(
            text(f"SELECT field_data FROM {table} WHERE name = :name"), {"name": name}
        )
        return result.scalar_one()


@pytest.mark.asyncio
@pytest.mark.parametrize("row", ["device", "port"])
async def test_a_save_that_sends_whole_floats_back_as_integers_keeps_them_stored(row):
    """Issue #1859: a row holding an untyped key with `8.0`, and `2.0` nested inside
    another, saved with the values a browser sends back (`8`, `2`) and one typed value
    changed, is accepted, and the column still holds `8.0` and `2.0`."""
    ids = await _seed()
    url = f"/devices/{ids['dev']}" if row == "device" else f"/ports/{ids['port']}"
    stored = {"host": "v-host", "cores": 8.0, "shape": {"ratio": 2.0, "sizes": [1.0, 2.5]}}
    await _store_untyped(ids, row, stored)
    sent = {**_as_a_browser_sends(stored), "host": "v-host-2"}
    assert json.dumps(sent) == (
        '{"host": "v-host-2", "cores": 8, "shape": {"ratio": 2, "sizes": [1, 2.5]}}'
    )
    try:
        async with await _client(_admin) as ac:
            resp = await ac.put(url, json={"field_data": sent})
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200, resp.text
    after = _typed(json.loads(await _stored_text(row)))
    assert after == _typed({**stored, "host": "v-host-2"})
    assert after["cores"] == ("float", "8.0")
    assert after["shape"]["ratio"] == ("float", "2.0")


@pytest.mark.asyncio
@pytest.mark.parametrize("row", ["device", "port"])
async def test_every_stored_value_sent_back_by_a_browser_is_kept_as_stored(row):
    """Every value of the round-trip table under its own untyped key, sent back as a
    browser sends it: the save is accepted and the stored text is unchanged."""
    ids = await _seed()
    url = f"/devices/{ids['dev']}" if row == "device" else f"/ports/{ids['port']}"
    stored = {"host": "v-host", **{f"k{i}": v for i, v in enumerate(ROUND_TRIP_VALUES.values())}}
    await _store_untyped(ids, row, stored)
    before = await _stored_text(row)
    try:
        async with await _client(_admin) as ac:
            resp = await ac.put(url, json={"field_data": _as_a_browser_sends(stored)})
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200, resp.text
    after = _typed(json.loads(await _stored_text(row)))
    assert after == _typed(json.loads(before)) == _typed(stored)


@pytest.mark.asyncio
@pytest.mark.parametrize("row", ["device", "port"])
@pytest.mark.parametrize(
    ("stored", "sent"),
    [
        (8.0, 9),
        (8.0, 8.5),
        ({"ratio": 2.0}, {"ratio": 3}),
        ({"ratio": 2.0}, {"ratio": 2, "extra": 1}),
        ({"ratio": 2.0, "extra": 1}, {"ratio": 2}),
        (1, True),
        (True, 1),
        (8.0, "8"),
        ([1.0, 2.0], [2, 1]),
        (2**53, 2**53 + 1),
        (2**63 - 1, 9223372036854775999),
        (2**63 - 1, 9223372036854778000),
        ({"ratio": 2.0, "n": 1}, {"ratio": 2, "n": 2}),
        (10**400, None),
    ],
)
async def test_a_save_that_changes_a_stored_untyped_value_is_still_refused(row, stored, sent):
    """Through the route, a value that is not the stored one (another number, a
    boolean against a number, a string, a changed nested value, the second of two
    values changed, a key added or left out inside it, another order, a neighbour of a
    big integer's browser form, or null for an integer no double holds) is the
    unknown-field 422 with its exact body, and the column is unchanged."""
    ids = await _seed()
    url = f"/devices/{ids['dev']}" if row == "device" else f"/ports/{ids['port']}"
    await _store_untyped(ids, row, {"host": "v-host", "cores": stored})
    before = await _stored_text(row)
    try:
        async with await _client(_admin) as ac:
            resp = await ac.put(url, json={"field_data": {"host": "v-host", "cores": sent}})
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": "Unknown fields: cores"}
    assert await _stored_text(row) == before


# --- one comparison for "in another case", and field types that count as password ---


# A spelling of a password field's key that one fold joins to it and the other keeps
# apart: `str.upper` joins a dotless i (U+0131) to `i`, `str.casefold` joins the Kelvin
# sign (U+212A) to `k`. `herd_common.field_masking.any_case_match` matches under either.
OTHER_SPELLINGS = {
    "dotless i, joined by upper": ("pin", "p\u0131n"),
    "Kelvin sign, joined by casefold": ("key", "\u212aey"),
}


@pytest.mark.parametrize("case", list(OTHER_SPELLINGS))
def test_a_recipe_attribute_either_fold_joins_to_a_password_key_is_masked(case):
    """On a dynamic instance a stored key the template does not define is masked when it
    is a password field's key in another case under `str.upper` or `str.casefold`, as
    execution withholds it and the assistant's tools drop it."""
    field, spelling = OTHER_SPELLINGS[case]
    template = DeviceTemplate(
        template_type="dynamic",
        sections=[{"name": "S", "fields": [{"key": field, "label": "P", "type": "password"}]}],
    )
    stored = {field: "1234", spelling: "5678", "mgmt": "10.0.0.9"}
    assert field_redaction.redact_row_field_data(template, stored) == (
        {field: MASK, spelling: MASK, "mgmt": "10.0.0.9"},
        False,
    )


@pytest.mark.parametrize("field_type", [None, "secret", "password"])
def test_a_field_whose_type_is_missing_or_unknown_is_masked_like_a_password(field_type):
    field = {"key": "token", "label": "T"}
    if field_type is not None:
        field["type"] = field_type
    template = DeviceTemplate(
        template_type="device",
        sections=[
            {"name": "S", "fields": [field, {"key": "host", "label": "H", "type": "string"}]}
        ],
    )
    assert field_redaction.redact_row_field_data(template, {"token": "v", "host": "h"}) == (
        {"token": MASK, "host": "h"},
        False,
    )


def test_the_known_non_password_types_are_the_template_schemas_other_types():
    """A field type the template schema accepts is either `password` or one of
    `NON_PASSWORD_FIELD_TYPES`: a new type is a decision, never shown by default."""
    import typing

    from app.schemas.template import FieldDefinition
    from herd_common.field_masking import NON_PASSWORD_FIELD_TYPES

    accepted = set(typing.get_args(FieldDefinition.model_fields["type"].annotation))
    assert accepted - {"password"} == NON_PASSWORD_FIELD_TYPES
    assert "password" in accepted
