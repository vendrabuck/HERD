"""A dynamic template keeps its driver and its hypervisor while instance devices of it
exist (INV-TPL-33, issues #1988 and #1989).

Teardown of a dynamic instance loads the template's current recipe driver (execution's
ledger row does not keep it) and acts on the hypervisor the ledger row names, which a
hypervisor delete may remove once no template references it (INV-HYP-7). So
`update_template` answers 409 with one fixed text per field to a change of `driver_id`
or of `hypervisor_id` on a dynamic template while any device of the template exists,
through `PUT /templates/{id}` and through a template import, and a refused update
changes nothing, the other fields of the same body included. A body that names the
field with its current value is not a change.

The space: (field changed: driver, hypervisor, both, neither, same value) x (template
kind: dynamic, device) x (instances: none, one of this template, one of ANOTHER
template). A device row has no soft-deleted state (`Device` has no such column, and
teardown deletes the row, INV-DYN-7), so there is no fourth instance case.
"""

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
from app.services.template_service import DRIVER_IN_USE_DETAIL, HYPERVISOR_IN_USE_DETAIL
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

_SECRET_GET = "app.services.hypervisor_service.httpx.AsyncClient.get"
_UNMANAGED = {"managed_by": None}
_TOKEN = {"X-Internal-Token": "test-token"}

# The texts as the specification states them (inventory.md, INV-TPL-33).
DRIVER_DETAIL = (
    "The driver of a dynamic template cannot be changed while instance devices of the "
    "template exist; wait for those instances to be torn down, or end the reservations "
    "that hold them, then edit the template"
)
HYPERVISOR_DETAIL = (
    "The hypervisor of a dynamic template cannot be changed while instance devices of "
    "the template exist; wait for those instances to be torn down, or end the "
    "reservations that hold them, then edit the template"
)
HYPERVISOR_ONLY_ON_DYNAMIC = "hypervisor_id is only valid on dynamic templates"
HYPERVISOR_IN_USE = "Cannot delete hypervisor: templates still reference it"

SECTIONS = [
    {
        "name": "Access",
        "fields": [
            {"key": "root_password", "label": "Root", "type": "password", "default": "s"},
            {"key": "image", "label": "Image", "type": "string"},
        ],
    }
]
# The other fields every update body carries, so a refusal must leave them as stored.
OTHER_FIELDS = {"name": "renamed", "description": "edited", "exclusive": False}

FIELD_CHANGES = ("driver", "hypervisor", "both", "neither", "same value")
INSTANCE_CASES = ("none", "one", "one of another template")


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


async def _driver(client, connection_type: str, name: str | None = None) -> dict:
    resp = await client.post(
        "/drivers",
        data={"name": name or f"D {uuid.uuid4()}", "connection_type": connection_type},
        files={"file": ("driver.zip", io.BytesIO(b"PK\x03\x04test"), "application/zip")},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _hypervisor(client, name: str | None = None) -> dict:
    body = {
        "name": name or f"HV-{uuid.uuid4()}",
        "endpoint": "https://pve.example:8006",
        "hypervisor_type": "proxmox",
        "secret_id": str(uuid.uuid4()),
    }
    with patch(_SECRET_GET, new=AsyncMock(return_value=httpx.Response(200, json=_UNMANAGED))):
        resp = await client.post("/hypervisors", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _template(client, kind: str, driver_id: str, hypervisor_id: str | None) -> dict:
    body = {"name": f"T-{uuid.uuid4()}", "sections": SECTIONS, "driver_id": driver_id}
    if kind == "dynamic":
        body |= {"template_type": "dynamic", "hypervisor_id": hypervisor_id}
    else:
        body |= {"template_type": "device", "vendor": "V", "model": "M"}
    resp = await client.post("/templates", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _instance(client, template_id: str) -> dict:
    resp = await client.post(
        "/devices/internal",
        headers=_TOKEN,
        json={
            "template_id": template_id,
            "reservation_id": str(uuid.uuid4()),
            "request_id": str(uuid.uuid4()),
            "field_data": {"image": "debian", "mgmt_address": "10.9.9.9"},
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _device(client, template_id: str) -> dict:
    resp = await client.post(
        "/devices",
        json={"name": f"d-{uuid.uuid4()}", "template_id": template_id, "topology_type": "PHYSICAL"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _stored(client, template_id: str) -> dict:
    resp = await client.get(f"/templates/{template_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _device_rows(client, device_ids: list[str]) -> list[tuple]:
    """Each device's own stored values (a device read also reports its template's
    current name and driver, which an accepted update changes)."""
    rows = []
    for device_id in device_ids:
        device = (await client.get(f"/devices/{device_id}")).json()
        rows.append(
            tuple(
                device[k]
                for k in ("id", "name", "template_id", "status", "topology_type", "field_data")
            )
        )
    return rows


async def _lab(client, kind: str, instances: str) -> dict:
    """A template of `kind` with its instance case, the ids of a second driver of the
    template's connection type and a second hypervisor, and every device id."""
    connection_type = "Hypervisor" if kind == "dynamic" else "Management"
    hv, other_hv = await _hypervisor(client), await _hypervisor(client)
    driver = await _driver(client, connection_type)
    other_driver = await _driver(client, connection_type)
    template = await _template(client, kind, driver["id"], hv["id"] if kind == "dynamic" else None)
    devices = []
    if instances == "one":
        if kind == "dynamic":
            devices.append(await _instance(client, template["id"]))
        else:
            devices.append(await _device(client, template["id"]))
    elif instances == "one of another template":
        # Another dynamic template on the same driver and hypervisor, with an instance.
        recipe = driver if kind == "dynamic" else await _driver(client, "Hypervisor")
        other = await _template(client, "dynamic", recipe["id"], hv["id"])
        devices.append(await _instance(client, other["id"]))
    return {
        "template": template,
        "other_driver": other_driver["id"],
        "other_hypervisor": other_hv["id"],
        "devices": [d["id"] for d in devices],
    }


def _body(change: str, lab: dict) -> dict:
    template = lab["template"]
    body = dict(OTHER_FIELDS)
    if change in ("driver", "both"):
        body["driver_id"] = lab["other_driver"]
    if change in ("hypervisor", "both"):
        body["hypervisor_id"] = lab["other_hypervisor"]
    if change == "same value":
        body["driver_id"] = template["driver_id"]
        body["hypervisor_id"] = template["hypervisor_id"]
    return body


def _expected(kind: str, change: str, instances: str) -> tuple[int, str | None]:
    """(status, detail) the update answers; None for a 200."""
    if kind == "device":
        if change in ("hypervisor", "both"):
            return 422, HYPERVISOR_ONLY_ON_DYNAMIC
        return 200, None
    if instances != "one" or change in ("neither", "same value"):
        return 200, None
    if change == "hypervisor":
        return 409, HYPERVISOR_DETAIL
    return 409, DRIVER_DETAIL


@pytest.mark.asyncio
@pytest.mark.parametrize("instances", INSTANCE_CASES)
@pytest.mark.parametrize("kind", ("dynamic", "device"))
@pytest.mark.parametrize("change", FIELD_CHANGES)
async def test_a_recipe_change_is_refused_exactly_while_an_instance_of_the_template_exists(
    client, change, kind, instances
):
    """Refused: a dynamic template's driver or hypervisor changed with an instance of
    it in place, 409 with that field's text (the driver's when both change), and
    nothing changes, the name, description, and exclusive flag of the same body
    included, nor any device. Accepted, with every field of the body stored: the same
    change with no instance or with only another template's instance, a body that
    changes neither or names both with their current values, and a device template's
    driver change beside its own device. A device template's hypervisor stays the 422
    of INV-TPL-16."""
    lab = await _lab(client, kind, instances)
    template_id = lab["template"]["id"]
    before = await _stored(client, template_id)
    devices_before = await _device_rows(client, lab["devices"])
    body = _body(change, lab)

    resp = await client.put(f"/templates/{template_id}", json=body)

    status, detail = _expected(kind, change, instances)
    assert resp.status_code == status, resp.text
    assert await _device_rows(client, lab["devices"]) == devices_before
    if detail is not None:
        assert resp.json() == {"detail": detail}
        assert await _stored(client, template_id) == before
        return
    stored = await _stored(client, template_id)
    assert stored == resp.json()
    for key, value in body.items():
        assert stored[key] == value, key


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ("driver_id", "hypervisor_id"))
async def test_the_change_is_allowed_once_the_instances_are_torn_down(client, field):
    lab = await _lab(client, "dynamic", "one")
    template_id = lab["template"]["id"]
    new = lab["other_driver"] if field == "driver_id" else lab["other_hypervisor"]
    refused = await client.put(f"/templates/{template_id}", json={field: new})
    assert refused.status_code == 409, refused.text
    deleted = await client.delete(f"/devices/{lab['devices'][0]}/internal", headers=_TOKEN)
    assert deleted.status_code == 204, deleted.text
    resp = await client.put(f"/templates/{template_id}", json={field: new})
    assert resp.status_code == 200, resp.text
    assert resp.json()[field] == new


@pytest.mark.asyncio
async def test_the_hypervisor_of_a_template_with_an_instance_cannot_be_deleted(client):
    """Issue #1989: the template cannot leave the hypervisor while its instance exists,
    so that hypervisor stays referenced and its delete stays refused (INV-HYP-7). Once
    the instance is torn down the template moves, and the old hypervisor deletes."""
    lab = await _lab(client, "dynamic", "one")
    template_id = lab["template"]["id"]
    old_hv = lab["template"]["hypervisor_id"]
    moved = await client.put(
        f"/templates/{template_id}", json={"hypervisor_id": lab["other_hypervisor"]}
    )
    assert (moved.status_code, moved.json()) == (409, {"detail": HYPERVISOR_DETAIL})
    refused = await client.delete(f"/hypervisors/{old_hv}")
    assert (refused.status_code, refused.json()) == (409, {"detail": HYPERVISOR_IN_USE})
    assert (await client.get(f"/hypervisors/{old_hv}")).status_code == 200

    deleted = await client.delete(f"/devices/{lab['devices'][0]}/internal", headers=_TOKEN)
    assert deleted.status_code == 204, deleted.text
    moved = await client.put(
        f"/templates/{template_id}", json={"hypervisor_id": lab["other_hypervisor"]}
    )
    assert moved.status_code == 200, moved.text
    gone = await client.delete(f"/hypervisors/{old_hv}")
    assert gone.status_code == 204, gone.text


@pytest.mark.asyncio
async def test_the_refusals_come_after_the_body_checks_and_before_the_password_rule(client):
    """With an instance in place: a driver of the wrong connection type is still the
    422 of INV-TPL-16, and an added field key the driver's context reserves is still
    INV-TPL-5's 422; a body that changes the driver and also drops a password field
    answers the driver's 409, not INV-TPL-31's; and a driver or hypervisor id no row
    has is a change, answered with this 409 before the commit could refuse it with
    INV-TPL-14's 422. Nothing changes any time."""
    lab = await _lab(client, "dynamic", "one")
    template_id = lab["template"]["id"]
    before = await _stored(client, template_id)
    management = await _driver(client, "Management")
    wrong = await client.put(f"/templates/{template_id}", json={"driver_id": management["id"]})
    assert wrong.status_code == 422, wrong.text
    assert wrong.json() == {"detail": "Dynamic templates require a Hypervisor-type driver"}
    reserved = [
        *SECTIONS,
        {"name": "R", "fields": [{"key": "device_name", "label": "M", "type": "string"}]},
    ]
    added = await client.put(
        f"/templates/{template_id}",
        json={"driver_id": lab["other_driver"], "sections": reserved},
    )
    assert added.status_code == 422, added.text
    assert added.json()["detail"].endswith("device_name")
    no_password = [{"name": "S", "fields": [{"key": "image", "label": "I", "type": "string"}]}]
    both = await client.put(
        f"/templates/{template_id}",
        json={"driver_id": lab["other_driver"], "sections": no_password},
    )
    assert (both.status_code, both.json()) == (409, {"detail": DRIVER_DETAIL})
    for field, detail in (("driver_id", DRIVER_DETAIL), ("hypervisor_id", HYPERVISOR_DETAIL)):
        unknown = await client.put(f"/templates/{template_id}", json={field: str(uuid.uuid4())})
        assert (unknown.status_code, unknown.json()) == (409, {"detail": detail})
    assert await _stored(client, template_id) == before


async def _import(client, row: dict):
    resp = await client.post(
        "/templates/import",
        params={"format": "json"},
        files={"file": ("t.json", io.BytesIO(json.dumps([row]).encode()), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ("driver", "hypervisor"))
async def test_a_template_import_row_that_moves_the_recipe_is_rejected(client, field):
    """The import updates an existing template through the same update: a row naming
    another driver or hypervisor is rejected with that field's text and nothing
    changes; a row naming the stored ones (an exported file re-imported) is updated."""
    driver = await _driver(client, "Hypervisor", name=f"drv-{uuid.uuid4().hex[:8]}")
    other_driver = await _driver(client, "Hypervisor", name=f"drv-{uuid.uuid4().hex[:8]}")
    hv = await _hypervisor(client, name=f"hv-{uuid.uuid4().hex[:8]}")
    other_hv = await _hypervisor(client, name=f"hv-{uuid.uuid4().hex[:8]}")
    template = await _template(client, "dynamic", driver["id"], hv["id"])
    await _instance(client, template["id"])
    before = await _stored(client, template["id"])
    row = {
        "name": template["name"],
        "template_type": "dynamic",
        "driver_name": driver["name"],
        "hypervisor_name": hv["name"],
        "description": "imported",
    }
    moved = dict(row)
    if field == "driver":
        moved["driver_name"] = other_driver["name"]
    else:
        moved["hypervisor_name"] = other_hv["name"]
    report = await _import(client, moved)
    assert (report["updated"], report["rejected"]) == (0, 1)
    detail = DRIVER_DETAIL if field == "driver" else HYPERVISOR_DETAIL
    assert report["rows"][0]["reason"] == detail
    assert await _stored(client, template["id"]) == before

    report = await _import(client, row)
    assert (report["updated"], report["rejected"]) == (1, 0), report
    assert (await _stored(client, template["id"]))["description"] == "imported"


def test_the_refusal_texts_are_the_ones_the_service_raises():
    assert (DRIVER_IN_USE_DETAIL, HYPERVISOR_IN_USE_DETAIL) == (DRIVER_DETAIL, HYPERVISOR_DETAIL)
