"""Audit fields on writes: the actor stamps and `updated_at`.

The service-level tests at the top pin `create_device` and `update_device`. The
route tests below pin the stamps through the API: the acting user (`created_by`,
`modified_by`, `assigned_by`, `author_name`, and the denormalized names) on the
writes of devices, templates, drivers, hypervisors, groups and grants, config
versions and apply jobs, and the bulk import, and `updated_at` advancing on an
update (INV-DEV-5, INV-DEV-10, INV-TPL-30, INV-DRV-24, INV-HYP-16, INV-GRP-19,
CFG-VER-1, CFG-JOB-7). Where a resource records an actor, a second user makes the
later write, so a write that dropped its actor cannot pass on the creator's stamp.
Where an update's `updated_at` is checked, the row is first set to a fixed past
instant, since SQLite's `now()` has one-second resolution. Ports record no actor,
and config versions and apply jobs have no `updated_at`.
"""

import io
import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device, TopologyType
from app.models.device_group import DeviceGroup
from app.models.driver_package import DriverPackage
from app.models.hypervisor import Hypervisor
from app.models.port import Port
from app.models.template import DeviceTemplate
from app.schemas.device import DeviceCreate, DeviceResponse, DeviceUpdate
from app.services.inventory_service import create_device, update_device
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"
engine = create_async_engine(TEST_DATABASE_URL, echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _create_driver(db) -> DriverPackage:
    driver = DriverPackage(
        name="AuditDriver",
        connection_type="Management",
        filename="audit.zip",
        storage_key="audit/audit.zip",
        size_bytes=100,
        sha256="audit123",
        uploaded_by="admin",
    )
    db.add(driver)
    await db.commit()
    await db.refresh(driver)
    return driver


async def _create_template(db) -> DeviceTemplate:
    driver = await _create_driver(db)
    template = DeviceTemplate(
        name="AuditTemplate",
        template_type="device",
        driver_id=driver.id,
        vendor="V",
        model="M",
        sections=[
            {
                "name": "General",
                "fields": [
                    {"key": "model", "label": "Model", "type": "string"},
                ],
            }
        ],
    )
    db.add(template)
    await db.commit()
    await db.refresh(template)
    return template


async def test_create_device_records_created_by_and_name():
    async with TestSessionLocal() as db:
        template = await _create_template(db)
        creator_id = uuid.uuid4()
        data = DeviceCreate(
            name="audit-dev-1",
            template_id=template.id,
            topology_type=TopologyType.PHYSICAL,
            field_data={"model": "X"},
        )
        device = await create_device(db, data, created_by=creator_id, created_by_name="alice")
        assert device.created_by == creator_id
        assert device.created_by_name == "alice"
        assert device.modified_by is None
        assert device.modified_by_name is None


async def test_create_device_without_audit_fields_is_null():
    async with TestSessionLocal() as db:
        template = await _create_template(db)
        data = DeviceCreate(
            name="audit-dev-null",
            template_id=template.id,
            topology_type=TopologyType.PHYSICAL,
            field_data={"model": "X"},
        )
        device = await create_device(db, data)
        assert device.created_by is None
        assert device.created_by_name is None


async def test_update_device_records_modified_by_and_name():
    async with TestSessionLocal() as db:
        template = await _create_template(db)
        creator_id = uuid.uuid4()
        modifier_id = uuid.uuid4()
        data = DeviceCreate(
            name="audit-dev-2",
            template_id=template.id,
            topology_type=TopologyType.PHYSICAL,
            field_data={"model": "X"},
        )
        device = await create_device(db, data, created_by=creator_id, created_by_name="alice")

        updated = await update_device(
            db,
            device.id,
            DeviceUpdate(name="audit-dev-2-renamed"),
            modified_by=modifier_id,
            modified_by_name="bob",
        )
        assert updated is not None
        assert updated.modified_by == modifier_id
        assert updated.modified_by_name == "bob"
        # Creator fields unchanged.
        assert updated.created_by == creator_id
        assert updated.created_by_name == "alice"


async def test_update_device_without_modifier_leaves_modified_fields_untouched():
    async with TestSessionLocal() as db:
        template = await _create_template(db)
        data = DeviceCreate(
            name="audit-dev-3",
            template_id=template.id,
            topology_type=TopologyType.PHYSICAL,
            field_data={"model": "X"},
        )
        device = await create_device(db, data, created_by=uuid.uuid4(), created_by_name="alice")
        # Update without passing modifier args: stays None.
        updated = await update_device(db, device.id, DeviceUpdate(name="audit-dev-3-renamed"))
        assert updated is not None
        assert updated.modified_by is None
        assert updated.modified_by_name is None


async def test_device_response_exposes_all_audit_fields():
    async with TestSessionLocal() as db:
        template = await _create_template(db)
        creator_id = uuid.uuid4()
        modifier_id = uuid.uuid4()
        data = DeviceCreate(
            name="audit-dev-4",
            template_id=template.id,
            topology_type=TopologyType.PHYSICAL,
            field_data={"model": "X"},
        )
        device = await create_device(db, data, created_by=creator_id, created_by_name="alice")
        await update_device(
            db,
            device.id,
            DeviceUpdate(name="audit-dev-4-renamed"),
            modified_by=modifier_id,
            modified_by_name="bob",
        )
        await db.refresh(device)

        response = DeviceResponse.model_validate(device)
        assert response.created_by == creator_id
        assert response.created_by_name == "alice"
        assert response.modified_by == modifier_id
        assert response.modified_by_name == "bob"


# --- every write route stamps its actor and advances updated_at ---

CREATOR = {"sub": "00000000-0000-0000-0000-00000000000a", "username": "alice", "role": "admin"}
EDITOR = {"sub": "00000000-0000-0000-0000-00000000000b", "username": "bob", "role": "admin"}
PAST = datetime(2020, 1, 1, tzinfo=timezone.utc)

_acting: dict = {"payload": CREATOR}


def _act_as(payload: dict) -> None:
    _acting["payload"] = payload


async def _override_get_db():
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture
async def client():
    _act_as(CREATOR)
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: _acting["payload"]
    with (
        patch("app.services.driver_service.upload_object"),
        patch("app.services.driver_service.delete_object"),
        patch(
            "app.routers.device_configs.find_blocking_reservations_for_device",
            new=AsyncMock(return_value=[]),
        ),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            yield ac
    app.dependency_overrides.clear()
    _act_as(CREATOR)


def _after_past(stamp: str) -> bool:
    """The stamp is a real write time: later than the fixed past instant by more
    than any clock skew could explain."""
    parsed = datetime.fromisoformat(stamp)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed > PAST + timedelta(days=365)


async def _backdate(model, row_id: str) -> None:
    async with TestSessionLocal() as db:
        await db.execute(update(model).where(model.id == uuid.UUID(row_id)).values(updated_at=PAST))
        await db.commit()


_counter = {"n": 0}


def _next(prefix: str) -> str:
    _counter["n"] += 1
    return f"{prefix}-{_counter['n']}"


async def _post_driver(client) -> dict:
    resp = await client.post(
        "/drivers",
        data={"name": _next("drv"), "connection_type": "Management"},
        files={"file": ("d.zip", io.BytesIO(b"PK\x03\x04"), "application/zip")},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _post_template(client, **extra) -> dict:
    body = {
        "name": _next("tpl"),
        "vendor": "V",
        "model": "M",
        "driver_id": (await _post_driver(client))["id"],
        "sections": [
            {"name": "General", "fields": [{"key": "model", "label": "Model", "type": "string"}]}
        ],
        **extra,
    }
    resp = await client.post("/templates", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _post_device(client, template_id: str | None = None) -> dict:
    if template_id is None:
        template_id = (await _post_template(client))["id"]
    resp = await client.post(
        "/devices",
        json={
            "name": _next("dev"),
            "template_id": template_id,
            "topology_type": "PHYSICAL",
            "field_data": {"model": "X"},
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_device_create_and_update_stamp_each_actor_through_the_api(client):
    """INV-DEV-5 and INV-DEV-10: the creator is recorded on create, with no modifier,
    and kept on update; the editor, a different user, is recorded on update, which
    advances `updated_at`; both are read back."""
    created = await _post_device(client)
    assert created["created_by"] == CREATOR["sub"]
    assert created["created_by_name"] == "alice"
    assert created["modified_by"] is None
    assert created["modified_by_name"] is None

    await _backdate(Device, created["id"])
    _act_as(EDITOR)
    resp = await client.put(f"/devices/{created['id']}", json={"name": _next("renamed")})
    assert resp.status_code == 200, resp.text
    read = (await client.get(f"/devices/{created['id']}")).json()
    for body in (resp.json(), read):
        assert body["created_by"] == CREATOR["sub"]
        assert body["created_by_name"] == "alice"
        assert body["modified_by"] == EDITOR["sub"]
        assert body["modified_by_name"] == "bob"
        assert _after_past(body["updated_at"])


@pytest.mark.asyncio
async def test_template_driver_and_hypervisor_updates_stamp_the_editor(client):
    """INV-TPL-30, INV-DRV-24, INV-HYP-16: a template or driver create leaves
    `modified_by` null, and a hypervisor create records the creator there. An update by
    another user records the editor as `modified_by` and advances `updated_at`; the
    read after the write answers the stored value."""
    template = await _post_template(client)
    driver = await _post_driver(client)
    # The secret-existence call shares httpx.AsyncClient with the test client, so
    # it is answered only around this one request.
    with patch(
        "app.services.hypervisor_service.httpx.AsyncClient.get",
        new=AsyncMock(return_value=httpx.Response(200, json={"managed_by": None})),
    ):
        hv_resp = await client.post(
            "/hypervisors",
            json={
                "name": _next("hv"),
                "endpoint": "https://pve.example:8006",
                "hypervisor_type": "proxmox",
                "secret_id": str(uuid.uuid4()),
            },
        )
    assert hv_resp.status_code == 201, hv_resp.text
    hypervisor = hv_resp.json()
    assert hypervisor["modified_by"] == CREATOR["sub"]
    assert template["modified_by"] is None
    assert driver["modified_by"] is None

    for model, row in (
        (DeviceTemplate, template),
        (DriverPackage, driver),
        (Hypervisor, hypervisor),
    ):
        await _backdate(model, row["id"])

    _act_as(EDITOR)
    writes = [
        (f"/templates/{template['id']}", {"description": "edited"}),
        (f"/drivers/{driver['id']}", {"description": "edited"}),
        (f"/hypervisors/{hypervisor['id']}", {"description": "edited"}),
    ]
    for path, body in writes:
        resp = await client.put(path, json=body)
        assert resp.status_code == 200, (path, resp.text)
        read = (await client.get(path)).json()
        for answer in (resp.json(), read):
            assert answer["modified_by"] == EDITOR["sub"], path
            assert answer["description"] == "edited", path
            assert _after_past(answer["updated_at"]), path


@pytest.mark.asyncio
async def test_port_update_advances_updated_at(client):
    """A port records no actor; an update advances its `updated_at` from a fixed past
    instant."""
    template = await _post_template(client)
    device = await _post_device(client, template["id"])
    port_template = await client.post(
        "/templates",
        json={
            "name": _next("port-tpl"),
            "template_type": "port",
            "sections": [
                {"name": "C", "fields": [{"key": "note", "label": "Note", "type": "string"}]}
            ],
        },
    )
    assert port_template.status_code == 201, port_template.text
    port = await client.post(
        f"/devices/{device['id']}/ports",
        json={
            "name": "eth0",
            "template_id": port_template.json()["id"],
            "field_data": {"note": "a"},
        },
    )
    assert port.status_code == 201, port.text
    port_id = port.json()["id"]
    await _backdate(Port, port_id)

    resp = await client.put(f"/ports/{port_id}", json={"field_data": {"note": "b"}})
    assert resp.status_code == 200, resp.text
    read = (await client.get(f"/ports/{port_id}")).json()
    assert read["field_data"] == {"note": "b"}
    assert _after_past(resp.json()["updated_at"])
    assert _after_past(read["updated_at"])


@pytest.mark.asyncio
async def test_group_create_update_and_grant_stamp_each_actor(client):
    """INV-GRP-19: a group records its creator and no modifier; an update by another
    user records that user as `modified_by` and advances `updated_at` on the update
    answer, the list, and the detail; a grant records the granting user as
    `assigned_by` on the detail and on the by-device lookup."""
    created = await client.post("/device-groups", json={"name": _next("grp")})
    assert created.status_code == 201, created.text
    group = created.json()
    assert group["created_by"] == CREATOR["sub"]
    assert group["modified_by"] is None
    device = await _post_device(client)
    added = await client.post(
        f"/device-groups/{group['id']}/devices/bulk", json={"device_ids": [device["id"]]}
    )
    assert added.json() == {"added": 1, "skipped": 0}
    await _backdate(DeviceGroup, group["id"])

    _act_as(EDITOR)
    ug = str(uuid.uuid4())
    granted = await client.post(
        f"/device-groups/{group['id']}/permissions/bulk", json={"user_group_ids": [ug]}
    )
    assert granted.json() == {"added": 1, "skipped": 0}
    resp = await client.put(f"/device-groups/{group['id']}", json={"description": "edited"})
    assert resp.status_code == 200, resp.text
    listed = (await client.get("/device-groups")).json()["items"]
    detail = (await client.get(f"/device-groups/{group['id']}")).json()
    for body in (resp.json(), next(g for g in listed if g["id"] == group["id"]), detail):
        assert body["created_by"] == CREATOR["sub"]
        assert body["modified_by"] == EDITOR["sub"]
        assert body["description"] == "edited"
        assert _after_past(body["updated_at"])
    assert [p["assigned_by"] for p in detail["user_groups"]] == [EDITOR["sub"]]

    with patch(
        "app.routers.device_groups.auth_groups.fetch_user_group_names",
        new=AsyncMock(return_value={}),
    ):
        membership = (await client.get(f"/device-groups/device/{device['id']}")).json()
    assert [[p["assigned_by"] for p in m["user_groups"]] for m in membership] == [[EDITOR["sub"]]]


@pytest.mark.asyncio
async def test_config_version_restore_and_schedule_stamp_the_acting_user(client):
    """CFG-VER-1 and CFG-JOB-7: a version names its creator and a job its scheduler. A
    restore (CFG-VER-9) by another user names the restorer as the new version's
    author."""
    device = await _post_device(client)
    created = await client.post(
        f"/devices/{device['id']}/config-versions", json={"config": {"vlan": 10}}
    )
    assert created.status_code == 201, created.text
    assert created.json()["created_by"] == CREATOR["sub"]
    assert created.json()["author_name"] == "alice"

    _act_as(EDITOR)
    restored = await client.post(
        f"/devices/{device['id']}/config-versions/{created.json()['id']}/restore", json={}
    )
    assert restored.status_code == 201, restored.text
    read = await client.get(f"/devices/{device['id']}/config-versions/{restored.json()['id']}")
    for body in (restored.json(), read.json()):
        assert body["created_by"] == EDITOR["sub"]
        assert body["author_name"] == "bob"

    when = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    job = await client.post(
        f"/devices/{device['id']}/config-versions/{created.json()['id']}/schedule",
        json={"scheduled_for": when},
    )
    assert job.status_code == 201, job.text
    listed = (await client.get(f"/devices/{device['id']}/apply-jobs")).json()["items"]
    for body in (job.json(), listed[0]):
        assert body["created_by"] == EDITOR["sub"]
        assert body["author_name"] == "bob"


async def _import(client, resource: str, items: list) -> dict:
    resp = await client.post(
        f"/{resource}/import",
        params={"format": "json"},
        files={"file": ("x.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_bulk_import_stamps_the_importing_user(client):
    """A device the import creates names the importer as creator; a device and a
    template the import updates name the importer as modifier, not the creator, and
    advance `updated_at` from a fixed past instant."""
    template = await _post_template(client)
    existing = await _post_device(client, template["id"])
    await _backdate(Device, existing["id"])
    await _backdate(DeviceTemplate, template["id"])

    _act_as(EDITOR)
    report = await _import(
        client,
        "devices",
        [
            {
                "name": "imported-new",
                "template_name": template["name"],
                "topology_type": "PHYSICAL",
                "field_data": {"model": "Y"},
            },
            {
                "name": existing["name"],
                "template_name": template["name"],
                "topology_type": "PHYSICAL",
                "field_data": {"model": "Z"},
            },
        ],
    )
    assert (report["created"], report["updated"], report["rejected"]) == (1, 1, 0), report
    devices = {d["name"]: d for d in (await client.get("/devices")).json()["items"]}
    new = devices["imported-new"]
    assert (new["created_by"], new["created_by_name"]) == (EDITOR["sub"], "bob")
    old = devices[existing["name"]]
    assert (old["created_by"], old["created_by_name"]) == (CREATOR["sub"], "alice")
    assert (old["modified_by"], old["modified_by_name"]) == (EDITOR["sub"], "bob")
    assert _after_past(old["updated_at"])

    row = (await client.get("/templates/export", params={"format": "json"})).json()["items"]
    row = [dict(r, description="imported") for r in row if r["name"] == template["name"]]
    report = await _import(client, "templates", row)
    assert (report["created"], report["updated"], report["rejected"]) == (0, 1, 0), report
    after = (await client.get(f"/templates/{template['id']}")).json()
    assert after["description"] == "imported"
    assert after["modified_by"] == EDITOR["sub"]
    assert _after_past(after["updated_at"])
