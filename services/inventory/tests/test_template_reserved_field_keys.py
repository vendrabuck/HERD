"""A template may not add a field key the driver's context reserves (#1785, INV-TPL-5).

The execution service writes a device's fields into the driver's context and names of
its own over them, so a field keyed `device_id` (or `DEVICE_ID`, which the child's
environment folds onto the same variable) would be stored and shown while the driver
received another value. The reserved names live in `herd_common.driver_context`; which
names they must be is pinned against the execution code by
`services/execution/tests/test_driver_context_metadata_keys.py`.

Create refuses every reserved key through the schema (422 at `["body"]`); an update,
through `PUT /templates/{id}` or a bulk import, refuses only a key the stored sections
do not already hold, with the same words, so a template stored before the rule keeps
loading and stays editable. Harness: the per-file pattern of `test_templates.py`.
"""

import io
import json
import logging
import uuid
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app import main as main_module
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.template import DeviceTemplate
from app.services.template_service import report_stored_field_keys
from herd_common.driver_context import RESERVED_FIELD_KEYS
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"
engine = create_async_engine(TEST_DATABASE_URL, echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

ADMIN_ID = "00000000-0000-0000-0000-000000000001"
_REFUSED = "Field keys reserved for driver context: "
_SECRET_GET = "app.services.hypervisor_service.httpx.AsyncClient.get"

# Each reserved name as written, upper-cased, and capitalized.
_RESERVED_SPELLINGS = [
    spelling
    for name in sorted(RESERVED_FIELD_KEYS)
    for spelling in (name, name.upper(), name.capitalize())
]
# Close to a reserved name, never one: each is an ordinary key on every type.
_ORDINARY_KEYS = ["device", "device_ids", "my_device_id", "userid", "secret", "HERD_user_id"]


async def override_get_db():
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(autouse=True)
def _mock_minio():
    with patch("app.services.driver_service.upload_object", side_effect=lambda *a, **k: None):
        yield


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": ADMIN_ID,
        "username": "admin",
        "role": "admin",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def _sections(*keys: str) -> list[dict]:
    return [{"name": "S", "fields": [{"key": k, "label": k, "type": "string"} for k in keys]}]


def _two_sections(first: tuple[str, ...], second: tuple[str, ...]) -> list[dict]:
    return [_sections(*first)[0], _sections(*second)[0] | {"name": "S2"}]


def _with_key(key: str, where: str) -> list[dict]:
    """`ip` and `key`, in one section (`first`) or `key` alone in the second of two."""
    if where == "first":
        return _sections("ip", key)
    return _two_sections(("ip",), (key,))


def _keys(template: dict) -> list[list[str]]:
    return [[f["key"] for f in section["fields"]] for section in template["sections"]]


async def _driver(client, connection_type: str = "Management") -> str:
    resp = await client.post(
        "/drivers",
        data={"name": f"Driver {uuid.uuid4()}", "connection_type": connection_type},
        files={"file": ("driver.zip", io.BytesIO(b"PK\x03\x04test"), "application/zip")},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _hypervisor(client) -> str:
    payload = {
        "name": f"HV-{uuid.uuid4()}",
        "endpoint": "https://pve.example:8006",
        "hypervisor_type": "proxmox",
        "secret_id": str(uuid.uuid4()),
    }
    answer = httpx.Response(200, json={"managed_by": None})
    with patch(_SECRET_GET, new=AsyncMock(return_value=answer)):
        resp = await client.post("/hypervisors", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _create_body(client, template_type: str, keys: tuple[str, ...]) -> dict:
    body = {
        "name": f"T-{uuid.uuid4()}",
        "template_type": template_type,
        "sections": _sections(*keys),
    }
    if template_type == "device":
        body |= {"driver_id": await _driver(client), "vendor": "V", "model": "M"}
    elif template_type == "dynamic":
        body |= {
            "driver_id": await _driver(client, "Hypervisor"),
            "hypervisor_id": await _hypervisor(client),
        }
    return body


def _schema_refusal(resp) -> str:
    assert resp.status_code == 422, resp.text
    [item] = resp.json()["detail"]
    assert item["loc"] == ["body"]
    return item["msg"]


_FROM_KEYS = object()


async def _stored_template(
    client,
    template_type: str,
    keys: tuple[str, ...],
    sections: Any = _FROM_KEYS,
    template_id: uuid.UUID | None = None,
) -> str:
    """A template stored with `keys` (or `sections`) as written, as one saved before
    the rule was."""
    body = await _create_body(client, template_type, keys)
    if sections is not _FROM_KEYS:
        body["sections"] = sections
    row = DeviceTemplate(
        id=template_id or uuid.uuid4(),
        name=body["name"],
        template_type=template_type,
        driver_id=uuid.UUID(body["driver_id"]) if "driver_id" in body else None,
        hypervisor_id=uuid.UUID(body["hypervisor_id"]) if "hypervisor_id" in body else None,
        vendor=body.get("vendor", "unknown"),
        model=body.get("model", "unknown"),
        sections=body["sections"],
    )
    async with TestSessionLocal() as session:
        session.add(row)
        await session.commit()
        return str(row.id)


# --- create ----------------------------------------------------------------------

_WHERE = ["first", "second"]


@pytest.mark.asyncio
@pytest.mark.parametrize("where", _WHERE)
@pytest.mark.parametrize("template_type", ["device", "dynamic"])
@pytest.mark.parametrize("key", _RESERVED_SPELLINGS)
async def test_create_refuses_a_reserved_field_key_naming_it(client, template_type, key, where):
    body = await _create_body(client, template_type, ())
    body["sections"] = _with_key(key, where)
    resp = await client.post("/templates", json=body)
    assert _schema_refusal(resp) == f"Value error, {_REFUSED}{key}"
    assert (await client.get("/templates")).json()["total"] == 0


@pytest.mark.asyncio
async def test_create_names_every_reserved_key_once_in_order(client):
    body = await _create_body(client, "device", ("user_id", "ip", "DEVICE_ID"))
    body["sections"].append(_sections("user_id", "host")[0] | {"name": "S2"})
    resp = await client.post("/templates", json=body)
    assert _schema_refusal(resp) == f"Value error, {_REFUSED}user_id, DEVICE_ID"


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["secret_", "secret_token", "SECRET_TOKEN"])
async def test_the_secret_prefix_is_refused_on_a_dynamic_template_only(client, key):
    resp = await client.post("/templates", json=await _create_body(client, "dynamic", (key,)))
    assert _schema_refusal(resp) == f"Value error, {_REFUSED}{key}"
    resp = await client.post("/templates", json=await _create_body(client, "device", (key,)))
    assert resp.status_code == 201, resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize("template_type", ["device", "dynamic", "port"])
async def test_create_accepts_keys_that_only_resemble_a_reserved_one(client, template_type):
    resp = await client.post(
        "/templates", json=await _create_body(client, template_type, tuple(_ORDINARY_KEYS))
    )
    assert resp.status_code == 201, resp.text
    keys = [f["key"] for f in resp.json()["sections"][0]["fields"]]
    assert keys == _ORDINARY_KEYS


@pytest.mark.asyncio
async def test_a_port_template_may_use_a_reserved_name(client):
    """A port template's fields never reach a driver's context."""
    keys = ("device_id", "USER_ID", "secret_token")
    resp = await client.post("/templates", json=await _create_body(client, "port", keys))
    assert resp.status_code == 201, resp.text


# --- update ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("where", _WHERE)
@pytest.mark.parametrize("template_type", ["device", "dynamic"])
@pytest.mark.parametrize("key", _RESERVED_SPELLINGS)
async def test_update_refuses_adding_a_reserved_field_key_and_changes_nothing(
    client, template_type, key, where
):
    created = await client.post(
        "/templates", json=await _create_body(client, template_type, ("ip",))
    )
    assert created.status_code == 201, created.text
    before = created.json()
    resp = await client.put(
        f"/templates/{before['id']}", json={"name": "Renamed", "sections": _with_key(key, where)}
    )
    assert (resp.status_code, resp.json()) == (422, {"detail": f"{_REFUSED}{key}"})
    after = (await client.get(f"/templates/{before['id']}")).json()
    assert after == before


@pytest.mark.asyncio
async def test_a_stored_reserved_key_keeps_loading_and_an_update_that_keeps_it_is_accepted(client):
    template_id = await _stored_template(client, "device", ("ip", "device_id"))
    read = await client.get(f"/templates/{template_id}")
    assert read.status_code == 200, read.text
    assert [f["key"] for f in read.json()["sections"][0]["fields"]] == ["ip", "device_id"]

    resp = await client.put(
        f"/templates/{template_id}", json={"sections": _sections("device_id", "ip", "host")}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["modified_by"] == ADMIN_ID
    resp = await client.put(f"/templates/{template_id}", json={"description": "edited"})
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "updated",
    [
        _two_sections(("ip",), ("device_id", "host")),
        _two_sections(("device_id", "ip"), ("host",)),
    ],
    ids=["kept-in-section-2", "moved-to-section-1"],
)
async def test_a_reserved_key_stored_in_section_2_may_be_kept_or_moved(client, updated):
    """The stored keys of every section count, and the key set, not the section, is
    compared: a key moved between sections is not added."""
    stored = _two_sections(("ip",), ("device_id",))
    template_id = await _stored_template(client, "device", (), sections=stored)
    resp = await client.put(f"/templates/{template_id}", json={"sections": updated})
    assert resp.status_code == 200, resp.text
    assert _keys(resp.json()) == _keys({"sections": updated})


@pytest.mark.asyncio
async def test_a_stored_reserved_key_may_be_renamed_away(client):
    template_id = await _stored_template(client, "dynamic", ("image", "request_id"))
    resp = await client.put(
        f"/templates/{template_id}", json={"sections": _sections("image", "req")}
    )
    assert resp.status_code == 200, resp.text
    assert [f["key"] for f in resp.json()["sections"][0]["fields"]] == ["image", "req"]


@pytest.mark.asyncio
async def test_an_update_beside_a_stored_reserved_key_refuses_only_the_added_ones(client):
    """The stored key is compared exactly: its upper-case spelling is a new key."""
    template_id = await _stored_template(client, "device", ("device_id",))
    resp = await client.put(
        f"/templates/{template_id}",
        json={"sections": _sections("device_id", "DEVICE_ID", "user_id")},
    )
    assert (resp.status_code, resp.json()) == (422, {"detail": f"{_REFUSED}DEVICE_ID, user_id"})


@pytest.mark.asyncio
async def test_a_reserved_key_added_in_section_2_beside_a_stored_one_is_refused(client):
    template_id = await _stored_template(client, "device", ("device_id", "ip"))
    resp = await client.put(
        f"/templates/{template_id}",
        json={"sections": _two_sections(("device_id", "ip"), ("user_id",))},
    )
    assert (resp.status_code, resp.json()) == (422, {"detail": f"{_REFUSED}user_id"})


@pytest.mark.asyncio
async def test_an_update_of_a_port_template_may_add_a_reserved_name(client):
    created = await client.post("/templates", json=await _create_body(client, "port", ("a",)))
    resp = await client.put(
        f"/templates/{created.json()['id']}", json={"sections": _sections("a", "device_id")}
    )
    assert resp.status_code == 200, resp.text


# --- the key character set: letters, digits, and underscores, nothing else --------

_FORMAT_REFUSED = "Field key must contain only alphanumeric characters and underscores"


@pytest.mark.asyncio
@pytest.mark.parametrize("template_type", ["device", "port"])
@pytest.mark.parametrize("key", ["ip\n", "ip\r\n", "\nip", "i\np", "ip "])
async def test_create_refuses_a_field_key_with_a_newline_or_other_character(
    client, template_type, key
):
    """A key with one final newline passes the field check (a stored one must stay
    editable) and is refused by the create check at `["body"]`; any other is refused
    at the key itself."""
    resp = await client.post("/templates", json=await _create_body(client, template_type, (key,)))
    assert resp.status_code == 422, resp.text
    [item] = resp.json()["detail"]
    loc = ["body"] if key == "ip\n" else ["body", "sections", 0, "fields", 0, "key"]
    assert (item["loc"], item["msg"]) == (loc, f"Value error, {_FORMAT_REFUSED}: {key!r}")
    assert "\n" not in item["msg"] and "\r" not in item["msg"]


@pytest.mark.asyncio
async def test_create_names_every_key_with_a_newline_once_in_order(client):
    body = await _create_body(client, "port", ())
    body["sections"] = _two_sections(("b\n", "ip"), ("a\n", "b\n"))
    resp = await client.post("/templates", json=body)
    assert _schema_refusal(resp) == f"Value error, {_FORMAT_REFUSED}: 'b\\n', 'a\\n'"


@pytest.mark.asyncio
async def test_create_accepts_the_plain_key(client):
    resp = await client.post("/templates", json=await _create_body(client, "port", ("ip",)))
    assert resp.status_code == 201, resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["ip\n", "ip\r\n", "\nip"])
async def test_update_refuses_adding_a_field_key_with_a_newline(client, key):
    created = await client.post("/templates", json=await _create_body(client, "port", ("a",)))
    before = created.json()
    resp = await client.put(f"/templates/{before['id']}", json={"sections": _sections("a", key)})
    assert resp.status_code == 422, resp.text
    if key == "ip\n":
        # The update schema lets one final newline through for stored keys; the
        # service refuses it as an added key, with the create path's words.
        assert resp.json() == {"detail": f"{_FORMAT_REFUSED}: 'ip\\n'"}
    else:
        [item] = resp.json()["detail"]
        assert item["msg"] == f"Value error, {_FORMAT_REFUSED}: {key!r}"
    assert (await client.get(f"/templates/{before['id']}")).json() == before


@pytest.mark.asyncio
async def test_a_stored_key_ending_in_a_newline_loads_stays_editable_and_can_be_renamed(client):
    """The old rule's `$` let one final newline through, so such a key may be stored."""
    template_id = await _stored_template(client, "device", (), sections=_sections("ip", "rack\n"))
    read = await client.get(f"/templates/{template_id}")
    assert read.status_code == 200, read.text
    assert _keys(read.json()) == [["ip", "rack\n"]]
    kept = _two_sections(("ip",), ("rack\n",))
    resp = await client.put(f"/templates/{template_id}", json={"sections": kept})
    assert resp.status_code == 200, resp.text
    resp = await client.put(f"/templates/{template_id}", json={"sections": _sections("ip", "rack")})
    assert resp.status_code == 200, resp.text
    assert _keys(resp.json()) == [["ip", "rack"]]


# --- bulk import, the other way a template is created or updated -----------------


async def _import(client, rows: list[dict]) -> dict:
    resp = await client.post(
        "/templates/import",
        params={"format": "json"},
        files={"file": ("t.json", io.BytesIO(json.dumps(rows).encode()), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("where", _WHERE)
async def test_a_bulk_import_refuses_a_row_that_creates_or_adds_a_reserved_key(client, where):
    """The import answers 200; the row is rejected with the refusal as its reason."""
    await _driver(client)
    driver_name = (await client.get("/drivers")).json()["items"][0]["name"]
    row = {
        "name": "Imported",
        "template_type": "device",
        "driver_name": driver_name,
        "vendor": "V",
        "model": "M",
        "sections": _with_key("user_id", where),
    }
    report = await _import(client, [row])
    assert report["rejected"] == 1
    assert report["rows"][0]["reason"] == f"row: Value error, {_REFUSED}user_id"

    report = await _import(client, [row | {"sections": _sections("ip")}])
    assert report["created"] == 1
    report = await _import(client, [row | {"sections": _with_key("Connection_Type", where)}])
    assert report["rejected"] == 1
    assert report["rows"][0]["reason"] == f"{_REFUSED}Connection_Type"


@pytest.mark.asyncio
async def test_a_bulk_import_refuses_a_row_that_creates_a_key_ending_in_a_newline(client):
    """An export of a template stored with such a key cannot be imported as a new one."""
    await _driver(client)
    driver_name = (await client.get("/drivers")).json()["items"][0]["name"]
    row = {
        "name": "Imported",
        "template_type": "device",
        "driver_name": driver_name,
        "vendor": "V",
        "model": "M",
        "sections": _sections("ip", "rack\n"),
    }
    report = await _import(client, [row])
    assert report["rejected"] == 1
    assert report["rows"][0]["reason"] == f"row: Value error, {_FORMAT_REFUSED}: 'rack\\n'"


# --- the startup report of stored templates that hold a reserved key -------------


@pytest.mark.asyncio
async def test_startup_reports_each_stored_template_holding_a_reserved_key(client, caplog):
    """INV-TPL-5: one WARNING per template, naming its id, type, and keys, in every
    section; names only, and nothing changes."""
    none = await _stored_template(client, "device", ("ip",))
    one = await _stored_template(client, "device", ("ip", "device_id"))
    two = await _stored_template(
        client,
        "dynamic",
        (),
        sections=_two_sections(("user_id", "image"), ("secret_token", "USER_ID")),
    )
    port = await _stored_template(client, "port", ("device_id",))
    before = {t: (await client.get(f"/templates/{t}")).json() for t in (none, one, two, port)}
    with caplog.at_level(logging.WARNING, logger="app.services.template_service"):
        await report_stored_field_keys(TestSessionLocal)
    reported = {
        r.template_id: (r.template_type, r.field_keys)
        for r in caplog.records
        if getattr(r, "action", None) == "template_reserved_field_keys"
    }
    assert reported == {
        one: ("device", ["device_id"]),
        two: ("dynamic", ["user_id", "secret_token", "USER_ID"]),
    }
    mine = [r for r in caplog.records if r.name == "app.services.template_service"]
    # `user_id` and `USER_ID` also differ only in case: that rule's own warning
    # (INV-TPL-32, test_template_case_colliding_field_keys.py) is the third.
    assert sorted((r.action, r.template_id) for r in mine) == sorted(
        [
            ("template_reserved_field_keys", one),
            ("template_reserved_field_keys", two),
            ("template_case_colliding_field_keys", two),
        ]
    )
    assert [r.levelno for r in mine] == [logging.WARNING] * 3
    assert "Template " + one in caplog.text and "device_id" in caplog.text
    after = {t: (await client.get(f"/templates/{t}")).json() for t in before}
    assert after == before


@pytest.mark.asyncio
async def test_startup_report_never_raises_on_a_database_error(caplog):
    def broken_session():
        raise OSError("database unreachable at db.internal:5432")

    with caplog.at_level(logging.WARNING, logger="app.services.template_service"):
        await report_stored_field_keys(broken_session)
    [record] = [r for r in caplog.records if r.name == "app.services.template_service"]
    assert record.getMessage() == "Stored field key check skipped (OSError)"
    assert "db.internal" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "malformed",
    [None, [], [{"name": "S", "fields": "not-a-list"}], ["not-a-list"]],
    ids=["null", "empty", "fields no list", "section no object"],
)
async def test_a_malformed_stored_template_is_skipped_and_the_check_goes_on(
    client, caplog, malformed
):
    """A template whose stored sections do not name its fields (INV-TPL-34) is named by
    id; the templates before and after it (the check reads them in id order) are still
    reported."""
    stored = (_sections("device_id"), malformed, _sections("user_id"))
    ids = [
        await _stored_template(
            client, "device", (), sections=sections, template_id=uuid.UUID(int=n)
        )
        for n, sections in enumerate(stored, start=1)
    ]
    before, bad, after = ids
    with caplog.at_level(logging.WARNING, logger="app.services.template_service"):
        await report_stored_field_keys(TestSessionLocal)
    mine = [r for r in caplog.records if r.name == "app.services.template_service"]
    by_action = {(r.action, r.template_id) for r in mine}
    assert by_action == {
        ("template_reserved_field_keys", before),
        ("template_field_keys_unreadable", bad),
        ("template_reserved_field_keys", after),
    }
    [skipped] = [r for r in mine if r.action == "template_field_keys_unreadable"]
    assert skipped.getMessage() == (
        f"Stored field key check skipped template {bad} "
        "(its stored sections do not name its fields)"
    )
    assert "not-a-list" not in caplog.text


@pytest.mark.asyncio
async def test_the_service_runs_the_report_at_startup(client, caplog):
    """Driving the lifespan: the report runs once, after the schema step (whose
    stand-in stores the template the report must then find), on the service's
    session factory."""
    body = await _create_body(client, "device", ())
    row = DeviceTemplate(
        name=body["name"],
        template_type="device",
        driver_id=uuid.UUID(body["driver_id"]),
        vendor="V",
        model="M",
        sections=_sections("device_id"),
    )

    async def schema_step(*args, **kwargs):
        async with TestSessionLocal() as session:
            session.add(row)
            await session.commit()

    with (
        patch.object(main_module, "create_all_and_stamp", AsyncMock(side_effect=schema_step)),
        patch.object(main_module, "_seed_no_pool", AsyncMock()),
        patch.object(main_module, "init_storage", lambda: None),
        # No broker here (issue #1945): the connect fails at once, and the relay is a
        # stand-in that returns.
        patch.object(main_module, "connect_nats", AsyncMock(side_effect=ConnectionRefusedError())),
        patch.object(main_module, "run_outbox_relay", AsyncMock()),
        patch.object(main_module, "AsyncSessionLocal", TestSessionLocal),
        patch.object(main_module.settings, "apply_scheduler_enabled", False),
        caplog.at_level(logging.WARNING, logger="app.services.template_service"),
    ):
        async with main_module.lifespan(main_module.app):
            pass
    reported = [
        (r.template_id, r.field_keys)
        for r in caplog.records
        if getattr(r, "action", None) == "template_reserved_field_keys"
    ]
    assert reported == [(str(row.id), ["device_id"])]
