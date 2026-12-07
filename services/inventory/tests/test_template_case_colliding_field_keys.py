"""A template may not add two field keys that differ only in case (#1802, INV-TPL-32).

The sandbox copies every entry of a driver's context into the child's environment
upper-cased, so `ip` and `IP` would be one variable there, holding whichever value
came last, while the device page shows both. Create refuses such a pair, in one
section or across two, on a `device` or `dynamic` template (422 at `["body"]`); an
update, through `PUT /templates/{id}` or a bulk import, refuses only a group that holds
a key it adds, so a template stored with a pair keeps loading and stays editable, and
the inventory service reports such a template at startup. The grouping itself is
pinned against the masking's comparison by `services/common/tests/test_driver_context.py`.
Harness: the per-file pattern of `test_template_reserved_field_keys.py`.
"""

import io
import json
import logging
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.template import DeviceTemplate
from app.services.template_service import report_stored_field_keys
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"
engine = create_async_engine(TEST_DATABASE_URL, echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

ADMIN_ID = "00000000-0000-0000-0000-000000000001"
_REFUSED = "Field keys that differ only in case: "
_RESERVED_REFUSED = "Field keys reserved for driver context: "
_SECRET_GET = "app.services.hypervisor_service.httpx.AsyncClient.get"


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


def _field(key: str, field_type: str = "string") -> dict:
    return {"key": key, "label": key, "type": field_type}


def _sections(*keys: str) -> list[dict]:
    return [{"name": "S", "fields": [_field(k) for k in keys]}]


def _two_sections(first: tuple[str, ...], second: tuple[str, ...]) -> list[dict]:
    return [_sections(*first)[0], _sections(*second)[0] | {"name": "S2"}]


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


async def _create_body(client, template_type: str, sections: list[dict]) -> dict:
    body = {"name": f"T-{uuid.uuid4()}", "template_type": template_type, "sections": sections}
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


async def _stored_template(client, template_type: str, sections: list[dict]) -> str:
    """A template stored with `sections` as written, as one saved before the rule was."""
    body = await _create_body(client, template_type, sections)
    row = DeviceTemplate(
        name=body["name"],
        template_type=template_type,
        driver_id=uuid.UUID(body["driver_id"]) if "driver_id" in body else None,
        hypervisor_id=uuid.UUID(body["hypervisor_id"]) if "hypervisor_id" in body else None,
        vendor=body.get("vendor", "unknown"),
        model=body.get("model", "unknown"),
        sections=sections,
    )
    async with TestSessionLocal() as session:
        session.add(row)
        await session.commit()
        return str(row.id)


# The class: sections holding keys that differ only in case, each with the refusal's
# list of groups. Every case-only spelling, a pair split across two sections, a pair
# where one field is password-typed, a group of three, and two groups at once.
_COLLIDING = [
    pytest.param(_sections("ip", "IP"), "ip, IP", id="lower-upper"),
    pytest.param(_sections("Ip", "iP"), "Ip, iP", id="mixed-mixed"),
    pytest.param(_sections("host", "IP", "ip"), "IP, ip", id="upper-first"),
    pytest.param(_two_sections(("ip",), ("IP",)), "ip, IP", id="across-sections"),
    pytest.param(
        [{"name": "S", "fields": [_field("pw", "password"), _field("PW")]}],
        "pw, PW",
        id="one-password-typed",
    ),
    pytest.param(_sections("ip", "IP", "Ip"), "ip, IP, Ip", id="three-spellings"),
    pytest.param(
        _two_sections(("ip", "mask"), ("MASK", "IP")), "ip, IP; mask, MASK", id="two-groups"
    ),
]
# Keys that are not case-only spellings of each other, and an exact repeat across
# sections (INV-TPL-6, one field): each is accepted.
_ACCEPTED = [
    pytest.param(_sections("ip", "ip_", "ip1", "IP_ADDR", "i_p"), id="near-misses"),
    pytest.param(_two_sections(("ip",), ("ip",)), id="exact-repeat-across-sections"),
]


# --- create ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("template_type", ["device", "dynamic"])
@pytest.mark.parametrize(("sections", "named"), _COLLIDING)
async def test_create_refuses_keys_that_differ_only_in_case_naming_them(
    client, template_type, sections, named
):
    resp = await client.post("/templates", json=await _create_body(client, template_type, sections))
    assert _schema_refusal(resp) == f"Value error, {_REFUSED}{named}"
    assert (await client.get("/templates")).json()["total"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("template_type", ["device", "dynamic", "port"])
@pytest.mark.parametrize("sections", _ACCEPTED)
async def test_create_accepts_keys_that_are_not_case_only_spellings(
    client, template_type, sections
):
    resp = await client.post("/templates", json=await _create_body(client, template_type, sections))
    assert resp.status_code == 201, resp.text
    assert _keys(resp.json()) == _keys({"sections": sections})


@pytest.mark.asyncio
@pytest.mark.parametrize(("sections", "named"), _COLLIDING)
async def test_a_port_template_may_hold_keys_that_differ_only_in_case(client, sections, named):
    """A port template's fields never reach a driver's context."""
    resp = await client.post("/templates", json=await _create_body(client, "port", sections))
    assert resp.status_code == 201, resp.text


@pytest.mark.asyncio
async def test_a_body_breaking_two_rules_gets_the_reserved_refusal_alone(client):
    body = await _create_body(client, "device", _sections("ip", "IP", "user_id"))
    resp = await client.post("/templates", json=body)
    assert _schema_refusal(resp) == f"Value error, {_RESERVED_REFUSED}user_id"


# --- update ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("template_type", ["device", "dynamic"])
@pytest.mark.parametrize(("sections", "named"), _COLLIDING)
async def test_update_refuses_adding_keys_that_differ_only_in_case_and_changes_nothing(
    client, template_type, sections, named
):
    created = await client.post(
        "/templates", json=await _create_body(client, template_type, _sections("host"))
    )
    assert created.status_code == 201, created.text
    before = created.json()
    resp = await client.put(
        f"/templates/{before['id']}", json={"name": "Renamed", "sections": sections}
    )
    assert (resp.status_code, resp.json()) == (422, {"detail": f"{_REFUSED}{named}"})
    after = (await client.get(f"/templates/{before['id']}")).json()
    assert after == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "updated",
    [
        _sections("IP", "ip", "host"),
        _two_sections(("ip",), ("IP", "host")),
        _sections("ip", "host"),
        _sections("IP"),
    ],
    ids=["kept-reordered", "kept-moved-to-section-2", "renamed-away", "one-kept-alone"],
)
@pytest.mark.parametrize("template_type", ["device", "dynamic"])
async def test_a_stored_pair_keeps_loading_and_an_update_that_adds_no_key_to_it_is_accepted(
    client, template_type, updated
):
    template_id = await _stored_template(client, template_type, _sections("ip", "IP"))
    read = await client.get(f"/templates/{template_id}")
    assert read.status_code == 200, read.text
    assert _keys(read.json()) == [["ip", "IP"]]
    resp = await client.put(f"/templates/{template_id}", json={"sections": updated})
    assert resp.status_code == 200, resp.text
    assert _keys(resp.json()) == _keys({"sections": updated})
    resp = await client.put(f"/templates/{template_id}", json={"description": "edited"})
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_a_re_cased_key_with_no_partner_is_accepted(client):
    """`IP` is an added key, but no other key of the new sections differs from it only
    in case, so there is no group to refuse."""
    created = await client.post(
        "/templates", json=await _create_body(client, "device", _sections("ip", "host"))
    )
    resp = await client.put(
        f"/templates/{created.json()['id']}", json={"sections": _sections("IP", "host")}
    )
    assert resp.status_code == 200, resp.text
    assert _keys(resp.json()) == [["IP", "host"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("template_type", ["device", "dynamic"])
async def test_re_casing_a_member_of_a_stored_pair_adds_a_key_and_is_refused(client, template_type):
    """`Ip` is not a key the stored sections hold, so it is added, and its group with
    the kept `ip` is named; the stored `IP` it replaces is not in the new sections."""
    template_id = await _stored_template(client, template_type, _sections("ip", "IP"))
    resp = await client.put(f"/templates/{template_id}", json={"sections": _sections("ip", "Ip")})
    assert (resp.status_code, resp.json()) == (422, {"detail": f"{_REFUSED}ip, Ip"})
    read = await client.get(f"/templates/{template_id}")
    assert _keys(read.json()) == [["ip", "IP"]]


@pytest.mark.asyncio
async def test_an_update_beside_a_stored_pair_refuses_only_the_groups_it_adds_to(client):
    """A third spelling joins the stored pair's group, which is named whole; a new pair
    elsewhere is named; the stored pair alone is never named."""
    template_id = await _stored_template(client, "device", _sections("ip", "IP", "mask"))
    resp = await client.put(
        f"/templates/{template_id}", json={"sections": _sections("ip", "IP", "Ip", "mask")}
    )
    assert (resp.status_code, resp.json()) == (422, {"detail": f"{_REFUSED}ip, IP, Ip"})
    resp = await client.put(
        f"/templates/{template_id}",
        json={"sections": _two_sections(("ip", "IP", "mask"), ("MASK",))},
    )
    assert (resp.status_code, resp.json()) == (422, {"detail": f"{_REFUSED}mask, MASK"})
    read = await client.get(f"/templates/{template_id}")
    assert _keys(read.json()) == [["ip", "IP", "mask"]]


@pytest.mark.asyncio
async def test_an_update_of_a_port_template_may_add_keys_that_differ_only_in_case(client):
    created = await client.post(
        "/templates", json=await _create_body(client, "port", _sections("a"))
    )
    resp = await client.put(
        f"/templates/{created.json()['id']}", json={"sections": _sections("a", "A")}
    )
    assert resp.status_code == 200, resp.text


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
async def test_a_bulk_import_refuses_a_row_that_creates_or_adds_keys_that_differ_only_in_case(
    client,
):
    """The import answers 200; the row is rejected with the refusal as its reason."""
    await _driver(client)
    driver_name = (await client.get("/drivers")).json()["items"][0]["name"]
    row = {
        "name": "Imported",
        "template_type": "device",
        "driver_name": driver_name,
        "vendor": "V",
        "model": "M",
        "sections": _two_sections(("ip",), ("IP",)),
    }
    report = await _import(client, [row])
    assert report["rejected"] == 1
    assert report["rows"][0]["reason"] == f"row: Value error, {_REFUSED}ip, IP"

    report = await _import(client, [row | {"sections": _sections("ip")}])
    assert report["created"] == 1
    report = await _import(client, [row | {"sections": _sections("ip", "Ip")}])
    assert report["rejected"] == 1
    assert report["rows"][0]["reason"] == f"{_REFUSED}ip, Ip"


# --- the startup report of stored templates that hold such a pair ------------------


@pytest.mark.asyncio
async def test_startup_reports_each_stored_template_holding_keys_that_differ_only_in_case(
    client, caplog
):
    """INV-TPL-32: one WARNING per template, naming its id, type, and each group, from
    every section; names only, and nothing changes. A template that also holds a
    reserved key gets that rule's warning as well."""
    none = await _stored_template(client, "device", _sections("ip", "host"))
    one = await _stored_template(client, "device", _two_sections(("ip",), ("IP",)))
    both = await _stored_template(
        client, "dynamic", _two_sections(("mask", "user_id"), ("MASK", "Mask"))
    )
    port = await _stored_template(client, "port", _sections("a", "A"))
    templates = (none, one, both, port)
    before = {t: (await client.get(f"/templates/{t}")).json() for t in templates}
    with caplog.at_level(logging.WARNING, logger="app.services.template_service"):
        await report_stored_field_keys(TestSessionLocal)
    mine = [r for r in caplog.records if r.name == "app.services.template_service"]
    reported = {
        (r.action, r.template_id): (r.template_type, r.field_keys)
        for r in mine
        if r.action == "template_case_colliding_field_keys"
    }
    assert reported == {
        ("template_case_colliding_field_keys", one): ("device", [["ip", "IP"]]),
        ("template_case_colliding_field_keys", both): ("dynamic", [["mask", "MASK", "Mask"]]),
    }
    assert sorted(r.action for r in mine) == [
        "template_case_colliding_field_keys",
        "template_case_colliding_field_keys",
        "template_reserved_field_keys",
    ]
    assert [r.levelno for r in mine] == [logging.WARNING] * 3
    [record] = [r for r in mine if r.template_id == one]
    assert record.getMessage() == (
        f"Template {one} (device) holds field keys that differ only in case: ip, IP"
    )
    after = {t: (await client.get(f"/templates/{t}")).json() for t in templates}
    assert after == before
