"""Stored field values whose key the template does not define (INV-RED-1, INV-RED-4).

Inventory does not rewrite stored devices or ports when a template changes, so a row's
`field_data` can hold a key its template no longer defines: the field was renamed,
re-cased, removed, or retyped, or the key was never a field. A non-admin read masks
every stored value `herd_common.field_masking.keys_treated_as_password` names: a key
the template defines as `password`, and a key the template does not define as a field
of another type. On a dynamic template's instance device an undefined key is the
recipe's returned instance attribute and is returned as stored (`docs/DRIVERS.md`,
"Credentials in returned field_data"), unless it equals a password field's key in
another case.

The matrix holds every read a non-admin has (the device list, the batch, the single
device, the port list, the single port) against every key history, for a device, a
port, and a dynamic instance, and compares each value with what the rule on main (a
mask over the template's `password` keys only) returned: nothing main masked is shown,
every key the template does not define is masked, and a key the template defines as
a field of another type is returned exactly as stored. Admin and internal reads stay
in clear (INV-RED-3).

The same file pins how an update treats such a key (INV-FIELD-1): it may carry it
with the value the row already stores, keeping it; leaving it out removes it; any
other value is refused as an unknown field.
"""

import uuid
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
from herd_common.enums import TopologyType
from httpx import ASGITransport, AsyncClient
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
    "blank": ("never in any template, empty", "", False),
}
# key: (history, stored value, masked on a dynamic instance)
DYNAMIC_KEYS = {
    "root_password": ("current password field", "v-root", True),
    "image_name": ("current text field", "v-image", False),
    "Root_Password": ("re-cased (Root_Password to root_password)", "v-root-recased", True),
    "mgmt_address": ("a recipe's returned attribute", "10.9.9.9", False),
    "root_pw": ("renamed away (root_pw to root_password)", "v-root-renamed", False),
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


async def _reads(ac: AsyncClient, ids: dict) -> dict:
    """Every device and port read of a non-admin: read name to row name to field_data."""
    listed = await ac.get("/devices")
    batch = await ac.post(
        "/devices/batch", json={"device_ids": [str(ids["dev"]), str(ids["inst"])]}
    )
    port_list = await ac.get(f"/devices/{ids['dev']}/ports")
    port = await ac.get(f"/ports/{ids['port']}")
    for resp in (listed, batch, port_list, port):
        assert resp.status_code == 200, resp.text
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
        out["single"][single.json()["name"]] = single.json()["field_data"]
    return out


async def _user_reads(ids: dict) -> dict:
    try:
        with patch(GROUPS, new=AsyncMock(return_value=[USER_GROUP])):
            async with await _client(_user) as ac:
                return await _reads(ac, ids)
    finally:
        app.dependency_overrides.clear()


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


def test_a_row_with_no_template_masks_every_non_empty_value():
    assert field_redaction.redact_row_field_data(None, {"a": "x", "b": "", "c": None}) == {
        "a": MASK,
        "b": "",
        "c": None,
    }
    assert field_redaction.redact_row_field_data(None, None) == {}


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
        ("new_key", "v"),
        ("PASSWORD", "v-renamed"),
    ],
)
async def test_an_update_that_changes_or_adds_an_untyped_key_is_refused(row, key, value):
    """An untyped key may only come back with the very JSON value the row stores
    under it (a list is not its one string, an empty string is not null, a key in
    another case is another key); otherwise the update is the unknown-field 422 and
    nothing is written."""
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


@pytest.mark.parametrize(
    ("kept", "sent", "same"),
    [
        (True, 1, False),
        (1, 1.0, False),
        ("1", 1, False),
        ({"a": 1, "b": 2}, {"b": 2, "a": 1}, True),
        (["a"], ["a"], True),
        (None, None, True),
    ],
)
def test_a_kept_value_is_compared_as_json(kept, sent, same):
    from app.services.inventory_service import _same_json

    assert _same_json(kept, sent) is same
