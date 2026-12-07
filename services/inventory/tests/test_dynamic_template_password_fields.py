"""A dynamic template keeps its password fields while instance devices of it exist (INV-TPL-31).

An instance device stores its template's password field values under the field's key
(a template default is copied in at create, INV-FIELD-2). On a dynamic template a stored
key the template does not define is kept as stored, since a recipe's returned instance
attributes have no template field (INV-RED-4). So an update of a dynamic template that
removes, renames, re-cases, or retypes a password field is refused with 409 while any
instance device of the template exists, through `PUT /templates/{id}` and through a
template import, and a refused update changes nothing. Adding a field, editing a
non-password field, moving or reordering fields, and changing a password field's label,
default, or `required` are not refused; neither is any change once no instance exists,
nor any change to a device template.
"""

import copy
import io
import json
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device_group import DeviceGroup
from app.services.template_service import PASSWORD_FIELD_IN_USE_DETAIL
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

_SECRET_GET = "app.services.hypervisor_service.httpx.AsyncClient.get"
_UNMANAGED = {"managed_by": None}
_TOKEN = {"X-Internal-Token": "test-token"}

DETAIL = (
    "A password field of a dynamic template cannot be removed, renamed, or retyped "
    "while instance devices of the template exist; wait for those instances to be "
    "torn down, or end the reservations that hold them, then edit the template"
)


def _field(key, field_type="password", **extra):
    field = {"key": key, "label": key, "type": field_type, **extra}
    if field_type == "dropdown":
        field.setdefault("options", ["a", "b"])
    return field


SECTIONS = [
    {
        "name": "Access",
        "fields": [_field("root_password", default="tpl-secret"), _field("image", "string")],
    },
    {"name": "Extra", "fields": [_field("cpu", "number")]},
]


def _sections(*section_fields):
    return [{"name": f"S{i}", "fields": list(fields)} for i, fields in enumerate(section_fields)]


# The updates refused while an instance exists: each one's sections.
REFUSED = {
    "the password field removed": _sections([_field("image", "string")], [_field("cpu", "number")]),
    "the password field renamed": _sections(
        [_field("admin_password"), _field("image", "string")], [_field("cpu", "number")]
    ),
    "the password field re-cased": _sections(
        [_field("Root_Password"), _field("image", "string")], [_field("cpu", "number")]
    ),
    **{
        f"the password field retyped to {field_type}": _sections(
            [_field("root_password", field_type), _field("image", "string")],
            [_field("cpu", "number")],
        )
        for field_type in ("string", "number", "boolean", "dropdown")
    },
}
# The updates allowed while an instance exists.
ALLOWED = {
    "a field added": _sections(
        [_field("root_password"), _field("image", "string"), _field("api_key")],
        [_field("cpu", "number")],
    ),
    "a non-password field edited": _sections(
        [_field("root_password"), _field("image", "dropdown", label="Image")],
        [_field("cpu", "string")],
    ),
    "a non-password field removed": _sections([_field("root_password")]),
    "the password field's label, default, and required changed": _sections(
        [
            _field("root_password", label="Root", default="other", required=True),
            _field("image", "string"),
        ],
        [_field("cpu", "number")],
    ),
    "fields reordered": _sections(
        [_field("image", "string"), _field("root_password")], [_field("cpu", "number")]
    ),
    "the password field moved to another section": _sections(
        [_field("image", "string")], [_field("cpu", "number"), _field("root_password")]
    ),
    "the password key also defined as text in another section": _sections(
        [_field("root_password"), _field("image", "string")],
        [_field("cpu", "number"), _field("root_password", "string")],
    ),
}


async def _override_get_db():
    async with TestSessionLocal() as session:
        yield session


def _admin():
    return {"sub": "00000000-0000-0000-0000-000000000001", "username": "a", "role": "admin"}


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with TestSessionLocal() as session:
        session.add(DeviceGroup(name="No Pool", description="Default group"))
        await session.commit()
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(autouse=True)
def _mock_minio():
    with patch("app.services.driver_service.upload_object", side_effect=lambda *a, **k: None):
        yield


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = _admin
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _driver(client, connection_type: str) -> str:
    resp = await client.post(
        "/drivers",
        data={"name": f"D {uuid.uuid4()}", "connection_type": connection_type},
        files={"file": ("driver.zip", io.BytesIO(b"PK\x03\x04test"), "application/zip")},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _dynamic_template(client) -> dict:
    driver_id = await _driver(client, "Hypervisor")
    hv = {
        "name": f"HV-{uuid.uuid4()}",
        "endpoint": "https://pve.example:8006",
        "hypervisor_type": "proxmox",
        "secret_id": str(uuid.uuid4()),
    }
    with patch(_SECRET_GET, new=AsyncMock(return_value=httpx.Response(200, json=_UNMANAGED))):
        hv_resp = await client.post("/hypervisors", json=hv)
    assert hv_resp.status_code == 201, hv_resp.text
    resp = await client.post(
        "/templates",
        json={
            "name": "VM",
            "template_type": "dynamic",
            "driver_id": driver_id,
            "hypervisor_id": hv_resp.json()["id"],
            "sections": SECTIONS,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _instance(client, template_id: str) -> dict:
    resp = await client.post(
        "/devices/internal",
        headers=_TOKEN,
        json={
            "template_id": template_id,
            "reservation_id": str(uuid.uuid4()),
            "field_data": {"image": "debian", "mgmt_address": "10.9.9.9"},
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _stored(client, template_id: str, device_id: str | None = None):
    template = (await client.get(f"/templates/{template_id}")).json()
    device = None
    if device_id is not None:
        device = (await client.get(f"/devices/{device_id}")).json()["field_data"]
    return template, device


@pytest.mark.asyncio
@pytest.mark.parametrize("change", list(REFUSED))
async def test_a_password_field_change_is_refused_while_an_instance_exists(client, change):
    """409 with the one text; the template (its name, sent in the same body, included)
    and the instance's stored values are unchanged."""
    template = await _dynamic_template(client)
    instance = await _instance(client, template["id"])
    assert instance["field_data"]["root_password"] == "tpl-secret"
    before = await _stored(client, template["id"], instance["id"])
    resp = await client.put(
        f"/templates/{template['id']}", json={"name": "renamed", "sections": REFUSED[change]}
    )
    assert resp.status_code == 409, resp.text
    assert resp.json() == {"detail": DETAIL}
    assert await _stored(client, template["id"], instance["id"]) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("change", list(REFUSED))
async def test_a_password_field_change_is_allowed_with_no_instance(client, change):
    template = await _dynamic_template(client)
    resp = await client.put(f"/templates/{template['id']}", json={"sections": REFUSED[change]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["sections"] == json.loads(json.dumps(_dumped(REFUSED[change])))


@pytest.mark.asyncio
async def test_a_password_field_change_is_allowed_once_the_instances_are_torn_down(client):
    template = await _dynamic_template(client)
    instance = await _instance(client, template["id"])
    sections = REFUSED["the password field renamed"]
    refused = await client.put(f"/templates/{template['id']}", json={"sections": sections})
    assert refused.status_code == 409, refused.text
    deleted = await client.delete(f"/devices/{instance['id']}/internal", headers=_TOKEN)
    assert deleted.status_code == 204, deleted.text
    resp = await client.put(f"/templates/{template['id']}", json={"sections": sections})
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize("change", list(ALLOWED))
async def test_an_edit_that_keeps_every_password_field_is_allowed_with_an_instance(client, change):
    template = await _dynamic_template(client)
    await _instance(client, template["id"])
    resp = await client.put(f"/templates/{template['id']}", json={"sections": ALLOWED[change]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["sections"] == json.loads(json.dumps(_dumped(ALLOWED[change])))


@pytest.mark.asyncio
async def test_an_update_without_sections_is_allowed_with_an_instance(client):
    template = await _dynamic_template(client)
    await _instance(client, template["id"])
    resp = await client.put(f"/templates/{template['id']}", json={"name": "VM 2"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["sections"] == template["sections"]


@pytest.mark.asyncio
async def test_a_device_templates_password_field_change_is_not_refused(client):
    """The rule is a dynamic template's: a device template's devices mask a stored key
    the template does not define (INV-RED-4), so renaming its password field with a
    device of it in place is allowed."""
    driver_id = await _driver(client, "Management")
    tpl = await client.post(
        "/templates",
        json={
            "name": "Phys",
            "vendor": "V",
            "model": "M",
            "driver_id": driver_id,
            "sections": SECTIONS,
        },
    )
    assert tpl.status_code == 201, tpl.text
    dev = await client.post(
        "/devices",
        json={"name": "d1", "template_id": tpl.json()["id"], "topology_type": "PHYSICAL"},
    )
    assert dev.status_code == 201, dev.text
    resp = await client.put(
        f"/templates/{tpl.json()['id']}", json={"sections": REFUSED["the password field renamed"]}
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_a_template_import_row_that_renames_a_password_field_is_rejected(client):
    """The import updates an existing template through the same update, so the row is
    rejected with the same text and nothing changes."""
    template = await _dynamic_template(client)
    instance = await _instance(client, template["id"])
    before = await _stored(client, template["id"], instance["id"])
    row = {
        "name": "VM",
        "template_type": "dynamic",
        "sections": REFUSED["the password field renamed"],
    }
    resp = await client.post(
        "/templates/import",
        params={"format": "json"},
        files={"file": ("t.json", io.BytesIO(json.dumps([row]).encode()), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert (report["updated"], report["rejected"]) == (0, 1)
    assert report["rows"][0]["reason"] == DETAIL
    assert await _stored(client, template["id"], instance["id"]) == before


def test_the_refusal_text_is_the_one_the_service_raises():
    assert PASSWORD_FIELD_IN_USE_DETAIL == DETAIL


def _dumped(sections: list) -> list:
    """The sections as the service stores them: each field with every schema key."""
    out = copy.deepcopy(sections)
    for section in out:
        for field in section["fields"]:
            field.setdefault("required", False)
            field.setdefault("default", None)
            field.setdefault("options", None)
    return out
