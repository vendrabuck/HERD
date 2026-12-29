"""Unit and functional tests for bulk import/export of devices and templates.

Covers: CSV and JSON round-trip, dry-run writing nothing, per-row error
handling (one bad row does not abort the batch), cross-instance reference
resolution by template name / driver name, and RBAC (admin-only).
"""

import asyncio
import concurrent.futures
import contextlib
import csv
import functools
import io
import itertools
import json
import logging
import sys
import threading
import uuid
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device
from app.models.template import DeviceTemplate
from app.services.bulk_service import (
    DEVICE_CSV_COLUMNS,
    IMPORT_JSON_UNREADABLE_DETAIL,
    JSON_CELL_UNREADABLE_REASON,
    TEMPLATE_CSV_COLUMNS,
    _coerce_json_cell,
    _RowReasonError,
    parse_import,
)
from fastapi import HTTPException
from herd_common.json_depth import JSON_OBJECT_MAX_DEPTH
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._names_apart import (
    add_device,
    add_driver,
    add_hypervisor,
    add_template,
    assert_round_trip_changes_nothing,
    before_blank_names_were_refused,
    import_file,
    seed_every_name,
)

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"

engine = create_async_engine(TEST_DATABASE_URL, echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def override_get_db():
    async with TestSessionLocal() as session:
        yield session


def override_auth_admin():
    return {"sub": "00000000-0000-0000-0000-000000000001", "username": "testadmin", "role": "admin"}


def override_auth_user():
    return {"sub": "00000000-0000-0000-0000-000000000002", "username": "testuser", "role": "user"}


_mock_storage: dict[str, bytes] = {}


def mock_upload_object(key: str, data: bytes, content_type: str = "") -> None:
    _mock_storage[key] = data


def mock_delete_object(key: str) -> None:
    _mock_storage.pop(key, None)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    _mock_storage.clear()
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(autouse=True)
def _mock_minio():
    from unittest.mock import patch

    with (
        patch("app.services.driver_service.upload_object", side_effect=mock_upload_object),
        patch("app.services.driver_service.delete_object", side_effect=mock_delete_object),
    ):
        yield


@pytest.fixture(autouse=True)
def _mock_reservation_guard():
    """Default the issue #391 delete guard to "no blocking reservations" so a
    device delete in this suite never reaches a real reservations service."""
    from unittest.mock import AsyncMock, patch

    with patch(
        "app.routers.devices.assert_device_deletable",
        new=AsyncMock(return_value=[]),
    ):
        yield


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = override_auth_admin
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def user_client():
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = override_auth_user
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


TEMPLATE_PAYLOAD = {
    "name": "Firewall",
    "icon": "data:image/png;base64,iVBOR",
    "sections": [
        {
            "name": "General",
            "fields": [
                {"key": "model", "label": "Model", "type": "string", "required": True},
                {"key": "rack", "label": "Rack", "type": "string"},
            ],
        },
    ],
}

_driver_counter = 0


async def _create_driver(client) -> str:
    global _driver_counter
    _driver_counter += 1
    resp = await client.post(
        "/drivers",
        data={"name": f"Driver {_driver_counter}", "connection_type": "Management"},
        files={"file": ("driver.zip", io.BytesIO(b"PK\x03\x04test"), "application/zip")},
    )
    assert resp.status_code == 201
    return resp.json()["id"]


async def _create_template(client, name="Firewall", vendor="Juniper", model="EX3300") -> dict:
    driver_id = await _create_driver(client)
    payload = {
        **TEMPLATE_PAYLOAD,
        "name": name,
        "driver_id": driver_id,
        "vendor": vendor,
        "model": model,
    }
    resp = await client.post("/templates", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _create_device(client, template_id, name="FW-01") -> dict:
    payload = {
        "name": name,
        "template_id": template_id,
        "topology_type": "PHYSICAL",
        "status": "AVAILABLE",
        "field_data": {"model": "EX3300", "rack": "A1"},
    }
    resp = await client.post("/devices", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


# Export ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_export_devices_json_carries_template_name_not_uuid(client):
    template = await _create_template(client)
    await _create_device(client, template["id"], name="FW-01")
    resp = await client.get("/devices/export", params={"format": "json"})
    assert resp.status_code == 200
    doc = resp.json()
    assert doc["resource"] == "devices"
    assert len(doc["items"]) == 1
    item = doc["items"][0]
    assert item["name"] == "FW-01"
    assert item["template_name"] == "Firewall"
    assert "template_id" not in item


@pytest.mark.asyncio
async def test_export_devices_csv(client):
    template = await _create_template(client)
    await _create_device(client, template["id"], name="FW-01")
    resp = await client.get("/devices/export", params={"format": "csv"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    body = resp.text
    assert "name,template_name,topology_type" in body.splitlines()[0]
    assert "FW-01" in body
    assert "Firewall" in body


@pytest.mark.asyncio
async def test_export_devices_csv_neutralizes_formula_trigger_cells(client):
    """issue #910: a device name or template_name beginning with a formula
    trigger (=, +, -, @, tab, CR) must be neutralized in the CSV export, not
    passed through for a spreadsheet to evaluate as a formula. topology_type
    and status are fixed enumerations and stay unquoted."""
    template = await _create_template(client, name="=cmd|' /c calc'!A0")
    await _create_device(client, template["id"], name="=1+1")
    resp = await client.get("/devices/export", params={"format": "csv"})
    assert resp.status_code == 200
    import csv as csv_module

    rows = list(csv_module.DictReader(io.StringIO(resp.text)))
    assert len(rows) == 1
    row = rows[0]
    assert row["name"] == "'=1+1"
    assert row["template_name"] == "'=cmd|' /c calc'!A0"
    assert row["topology_type"] == "PHYSICAL"
    assert row["status"] == "AVAILABLE"


@pytest.mark.asyncio
async def test_export_templates_csv_neutralizes_formula_trigger_cells(client):
    """issue #910: the free-text template columns (name, driver_name, icon,
    description, vendor, model, part_number) are neutralized; template_type
    and exclusive are a fixed enumeration and a bool, unquoted; sections is a
    JSON blob whose first character is always "[" and needs no quoting."""
    driver_id = await _create_driver(client)
    payload = {
        **TEMPLATE_PAYLOAD,
        "name": "=1+1",
        "driver_id": driver_id,
        "vendor": "-vendor",
        "model": "@model",
        "part_number": "+partnum",
        "description": "\tdescription",
        "icon": "data:image/png;base64,iVBOR",
    }
    resp = await client.post("/templates", json=payload)
    assert resp.status_code == 201, resp.text
    resp = await client.get("/templates/export", params={"format": "csv"})
    assert resp.status_code == 200
    import csv as csv_module

    rows = list(csv_module.DictReader(io.StringIO(resp.text)))
    row = rows[0]
    assert row["name"] == "'=1+1"
    assert row["vendor"] == "'-vendor"
    assert row["model"] == "'@model"
    assert row["part_number"] == "'+partnum"
    assert row["description"] == "'\tdescription"
    # icon is a data: URI, no trigger character leads it, so untouched.
    assert row["icon"] == "data:image/png;base64,iVBOR"
    assert row["template_type"] == "device"
    assert row["sections"].startswith("[")


@pytest.mark.asyncio
async def test_export_templates_json_carries_driver_name(client):
    await _create_template(client, name="Firewall")
    resp = await client.get("/templates/export", params={"format": "json"})
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert items[0]["name"] == "Firewall"
    assert items[0]["driver_name"] is not None
    assert "driver_id" not in items[0]


# Round-trip -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_template_then_device_json_roundtrip(client):
    template = await _create_template(client, name="Firewall")
    await _create_device(client, template["id"], name="FW-01")

    tmpl_export = (await client.get("/templates/export", params={"format": "json"})).text
    dev_export = (await client.get("/devices/export", params={"format": "json"})).text

    # Simulate a fresh instance: drop and recreate the schema.
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    # Recreate the driver so the template import resolves driver_name.
    await _create_driver(client)
    # Rename driver to match export: export used "Driver N"; simplest is to
    # import templates with no driver dependency mismatch by re-exporting name.
    # Instead, verify device import resolves template_name after template import.

    tmpl_items = json.loads(tmpl_export)["items"]
    # Point the template at the freshly created driver by name.
    drivers = (await client.get("/drivers")).json()["items"]
    driver_name = drivers[0]["name"] if drivers else None
    if driver_name:
        for it in tmpl_items:
            it["driver_name"] = driver_name
    resp = await client.post(
        "/templates/import",
        params={"format": "json"},
        files={"file": ("t.json", io.BytesIO(json.dumps(tmpl_items).encode()), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["created"] == 1
    assert report["rejected"] == 0

    resp = await client.post(
        "/devices/import",
        params={"format": "json"},
        files={"file": ("d.json", io.BytesIO(dev_export.encode()), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["created"] == 1
    assert report["rejected"] == 0

    devices = await client.get("/devices")
    names = [d["name"] for d in devices.json()["items"]]
    assert "FW-01" in names


@pytest.mark.asyncio
async def test_template_reimport_omitting_vendor_model_preserves_them(client):
    """Issue #283: exporting a template, stripping vendor/model from the row, and
    re-importing takes the update path and preserves the stored (NOT NULL)
    vendor/model instead of nulling them and rejecting the row."""
    await _create_template(client, name="Firewall", vendor="Juniper", model="EX3300")
    items = (await client.get("/templates/export", params={"format": "json"})).json()["items"]
    assert items[0]["vendor"] == "Juniper"
    row = dict(items[0])
    row.pop("vendor", None)
    row.pop("model", None)
    resp = await client.post(
        "/templates/import",
        params={"format": "json"},
        files={"file": ("t.json", io.BytesIO(json.dumps([row]).encode()), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["updated"] == 1
    assert report["created"] == 0
    assert report["rejected"] == 0
    after = (await client.get("/templates/export", params={"format": "json"})).json()["items"]
    assert after[0]["vendor"] == "Juniper"
    assert after[0]["model"] == "EX3300"


@pytest.mark.asyncio
async def test_template_reexport_reimport_is_noop_update(client):
    """The export/import round-trip invariant: re-importing an unedited export is
    an update that changes nothing (issue #283). Every exported field is applied
    back to its own value, so a second export matches the first byte-for-byte."""
    await _create_template(client, name="Firewall", vendor="Juniper", model="EX3300")
    before = (await client.get("/templates/export", params={"format": "json"})).json()["items"]
    resp = await client.post(
        "/templates/import",
        params={"format": "json"},
        files={"file": ("t.json", io.BytesIO(json.dumps(before).encode()), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["updated"] == 1
    assert report["created"] == 0
    assert report["rejected"] == 0
    after = (await client.get("/templates/export", params={"format": "json"})).json()["items"]
    assert after == before


@pytest.mark.asyncio
async def test_device_csv_roundtrip(client):
    template = await _create_template(client, name="Firewall")
    await _create_device(client, template["id"], name="FW-01")
    csv_body = (await client.get("/devices/export", params={"format": "csv"})).text

    # Delete the device, re-import from CSV.
    devs = (await client.get("/devices")).json()["items"]
    await client.delete(f"/devices/{devs[0]['id']}")

    resp = await client.post(
        "/devices/import",
        params={"format": "csv"},
        files={"file": ("d.csv", io.BytesIO(csv_body.encode()), "text/csv")},
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["created"] == 1
    assert report["rejected"] == 0
    devices = (await client.get("/devices")).json()["items"]
    assert any(d["name"] == "FW-01" and d["field_data"].get("rack") == "A1" for d in devices)


# Update path ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_device_csv_roundtrip_with_formula_trigger_name(client):
    """issue #910 round trip: exporting a device named "=1+1" and importing
    that CSV back in must restore the exact original name, never a name
    still carrying the export's neutralizing quote."""
    template = await _create_template(client, name="Firewall")
    await _create_device(client, template["id"], name="=1+1")
    csv_body = (await client.get("/devices/export", params={"format": "csv"})).text
    # Sanity: the export really did neutralize the name.
    assert "'=1+1" in csv_body

    devs = (await client.get("/devices")).json()["items"]
    await client.delete(f"/devices/{devs[0]['id']}")

    resp = await client.post(
        "/devices/import",
        params={"format": "csv"},
        files={"file": ("d.csv", io.BytesIO(csv_body.encode()), "text/csv")},
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["created"] == 1
    assert report["rejected"] == 0
    devices = (await client.get("/devices")).json()["items"]
    assert any(d["name"] == "=1+1" for d in devices)
    assert not any(d["name"] == "'=1+1" for d in devices)


@pytest.mark.asyncio
async def test_template_csv_roundtrip_with_formula_trigger_name(client):
    """issue #910 round trip: exporting a template named "=1+1" and
    importing that CSV back in (matched by name, so this is an update in
    place) must keep the exact original name, never rename it to a
    quote-carrying variant."""
    await _create_template(client, name="=1+1")
    csv_body = (await client.get("/templates/export", params={"format": "csv"})).text
    # Sanity: the export really did neutralize the name.
    assert "'=1+1" in csv_body

    resp = await client.post(
        "/templates/import",
        params={"format": "csv"},
        files={"file": ("t.csv", io.BytesIO(csv_body.encode()), "text/csv")},
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["updated"] == 1
    assert report["created"] == 0
    assert report["rejected"] == 0
    templates = (await client.get("/templates")).json()["items"]
    assert any(t["name"] == "=1+1" for t in templates)
    assert not any(t["name"] == "'=1+1" for t in templates)


@pytest.mark.asyncio
async def test_import_existing_device_is_update(client):
    template = await _create_template(client, name="Firewall")
    await _create_device(client, template["id"], name="FW-01")
    items = [
        {
            "name": "FW-01",
            "template_name": "Firewall",
            "topology_type": "PHYSICAL",
            "status": "MAINTENANCE",
            "field_data": {"model": "EX3300", "rack": "B2"},
            "poll_interval_seconds": None,
        }
    ]
    resp = await client.post(
        "/devices/import",
        params={"format": "json"},
        files={"file": ("d.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )
    report = resp.json()
    assert report["updated"] == 1
    assert report["created"] == 0
    devices = (await client.get("/devices")).json()["items"]
    fw = next(d for d in devices if d["name"] == "FW-01")
    assert fw["status"] == "MAINTENANCE"
    assert fw["field_data"]["rack"] == "B2"


# Dry run --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dry_run_writes_nothing(client):
    await _create_template(client, name="Firewall")
    items = [
        {
            "name": "DRY-01",
            "template_name": "Firewall",
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "X"},
            "poll_interval_seconds": None,
        }
    ]
    resp = await client.post(
        "/devices/import",
        params={"format": "json", "dry_run": "true"},
        files={"file": ("d.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )
    report = resp.json()
    assert report["dry_run"] is True
    assert report["created"] == 1
    assert report["rows"][0]["action"] == "create"
    # Nothing was written.
    devices = (await client.get("/devices")).json()["items"]
    assert all(d["name"] != "DRY-01" for d in devices)


# Per-row error handling -----------------------------------------------------


@pytest.mark.asyncio
async def test_one_bad_row_does_not_abort_batch(client):
    await _create_template(client, name="Firewall")
    items = [
        {
            "name": "GOOD-01",
            "template_name": "Firewall",
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "X"},
        },
        {
            "name": "BAD-01",
            "template_name": "DoesNotExist",
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {},
        },
        {
            "name": "GOOD-02",
            "template_name": "Firewall",
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "Y"},
        },
    ]
    resp = await client.post(
        "/devices/import",
        params={"format": "json"},
        files={"file": ("d.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )
    report = resp.json()
    assert report["created"] == 2
    assert report["rejected"] == 1
    rejected = [r for r in report["rows"] if r["action"] == "reject"][0]
    assert rejected["identity"] == "BAD-01"
    assert "template not found" in rejected["reason"]
    devices = (await client.get("/devices")).json()["items"]
    created_names = {d["name"] for d in devices}
    assert {"GOOD-01", "GOOD-02"} <= created_names
    assert "BAD-01" not in created_names


@pytest.mark.asyncio
async def test_missing_name_is_rejected(client):
    await _create_template(client, name="Firewall")
    items = [{"template_name": "Firewall", "topology_type": "PHYSICAL", "field_data": {}}]
    resp = await client.post(
        "/devices/import",
        params={"format": "json"},
        files={"file": ("d.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )
    report = resp.json()
    assert report["rejected"] == 1
    assert "name" in report["rows"][0]["reason"]


# RBAC -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_export_requires_admin(user_client):
    resp = await user_client.get("/devices/export", params={"format": "json"})
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_import_requires_admin(user_client):
    resp = await user_client.post(
        "/devices/import",
        params={"format": "json"},
        files={"file": ("d.json", io.BytesIO(b"[]"), "application/json")},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_template_import_resolves_driver_by_name(client):
    # Create a driver so the imported template can resolve it by name.
    await _create_driver(client)
    drivers = (await client.get("/drivers")).json()["items"]
    driver_name = drivers[0]["name"]
    items = [
        {
            "name": "ImportedTemplate",
            "template_type": "device",
            "driver_name": driver_name,
            "exclusive": True,
            "vendor": "Acme",
            "model": "M1",
            "sections": TEMPLATE_PAYLOAD["sections"],
        }
    ]
    resp = await client.post(
        "/templates/import",
        params={"format": "json"},
        files={"file": ("t.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )
    report = resp.json()
    assert report["created"] == 1, report
    templates = (await client.get("/templates")).json()["items"]
    assert any(t["name"] == "ImportedTemplate" for t in templates)


@pytest.mark.asyncio
async def test_resolve_by_name_internal(client):
    template = await _create_template(client, name="Firewall")
    await _create_device(client, template["id"], name="FW-01")
    await _create_device(client, template["id"], name="FW-02")
    resp = await client.post(
        "/devices/resolve-by-name",
        json={"names": ["FW-01", "FW-02", "MISSING"]},
        headers={"X-Internal-Token": "test-token"},
    )
    assert resp.status_code == 200
    resolved = resp.json()["resolved"]
    assert set(resolved.keys()) == {"FW-01", "FW-02"}


@pytest.mark.asyncio
async def test_resolve_by_name_requires_internal_token(client):
    resp = await client.post(
        "/devices/resolve-by-name",
        json={"names": ["FW-01"]},
        headers={"X-Internal-Token": "wrong"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_template_import_rejects_unknown_driver(client):
    items = [
        {
            "name": "T2",
            "template_type": "device",
            "driver_name": "NoSuchDriver",
            "vendor": "Acme",
            "model": "M1",
            "sections": TEMPLATE_PAYLOAD["sections"],
        }
    ]
    resp = await client.post(
        "/templates/import",
        params={"format": "json"},
        files={"file": ("t.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )
    report = resp.json()
    assert report["rejected"] == 1
    assert "driver not found" in report["rows"][0]["reason"]


# Encoding (issue #1022) -----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/devices/import", "/templates/import"])
async def test_non_utf8_import_file_is_422_naming_the_encoding(client, path):
    """issue #1022: a Latin-1 CSV raised UnicodeDecodeError, a 500. It is a
    client input error: 422 naming the expected encoding, and nothing written."""
    await _create_template(client, name="Firewall")
    body = "name,template_name\ncaf\xe9,Firewall\n".encode("latin-1")
    resp = await client.post(
        path,
        params={"format": "csv"},
        files={"file": ("d.csv", io.BytesIO(body), "text/csv")},
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == (
        "Import file must be UTF-8 encoded; re-save it as UTF-8 and retry"
    )
    devices = (await client.get("/devices")).json()["items"]
    assert devices == []


# Partial-column device update (issue #1016) ---------------------------------


async def _create_device_with_poll(client, template_id, name="FW-01") -> dict:
    payload = {
        "name": name,
        "template_id": template_id,
        "topology_type": "PHYSICAL",
        "status": "AVAILABLE",
        "field_data": {"model": "EX3300", "rack": "s3cret-rack"},
        "poll_interval_seconds": 60,
    }
    resp = await client.post("/devices", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _import(client, body: bytes, fmt: str) -> dict:
    resp = await client.post(
        "/devices/import",
        params={"format": fmt},
        files={"file": (f"d.{fmt}", io.BytesIO(body), "text/plain")},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _device_by_name(client, name: str) -> dict:
    devices = (await client.get("/devices")).json()["items"]
    return next(d for d in devices if d["name"] == name)


@pytest.mark.asyncio
async def test_device_json_reimport_omitting_columns_keeps_stored_values(client):
    """issue #1016: a JSON row without field_data or poll_interval_seconds
    used to replace field_data with {} and clear the poll interval."""
    template = await _create_template(client, name="Firewall")
    await _create_device_with_poll(client, template["id"])
    items = [{"name": "FW-01", "template_name": "Firewall", "status": "MAINTENANCE"}]
    report = await _import(client, json.dumps(items).encode(), "json")
    assert report["updated"] == 1, report
    assert report["rejected"] == 0
    fw = await _device_by_name(client, "FW-01")
    assert fw["status"] == "MAINTENANCE"
    assert fw["topology_type"] == "PHYSICAL"
    assert fw["field_data"] == {"model": "EX3300", "rack": "s3cret-rack"}
    assert fw["poll_interval_seconds"] == 60


@pytest.mark.asyncio
async def test_device_csv_export_drop_columns_reimport_keeps_omitted_values(client):
    """Round trip: export CSV, delete the field_data and poll columns, edit
    status, import. The omitted values survive and the edited one lands."""
    template = await _create_template(client, name="Firewall")
    await _create_device_with_poll(client, template["id"])
    csv_body = (await client.get("/devices/export", params={"format": "csv"})).text

    import csv as _csv

    rows = list(_csv.DictReader(io.StringIO(csv_body)))
    keep = ["name", "template_name", "topology_type", "status"]
    out = io.StringIO()
    writer = _csv.DictWriter(out, fieldnames=keep, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        row["status"] = "OFFLINE"
        writer.writerow(row)

    report = await _import(client, out.getvalue().encode(), "csv")
    assert report["updated"] == 1, report
    fw = await _device_by_name(client, "FW-01")
    assert fw["status"] == "OFFLINE"
    assert fw["field_data"] == {"model": "EX3300", "rack": "s3cret-rack"}
    assert fw["poll_interval_seconds"] == 60


@pytest.mark.asyncio
async def test_device_csv_name_and_template_only_is_a_no_op_update(client):
    """The issue's CSV repro: `name,template_name` for an existing device used
    to be rejected as "Device with name ... already exists" (a NOT NULL failure
    on the omitted status and topology_type). It is now an update that changes
    nothing."""
    template = await _create_template(client, name="Firewall")
    before = await _create_device_with_poll(client, template["id"])
    report = await _import(client, b"name,template_name\nFW-01,Firewall\n", "csv")
    assert report["updated"] == 1, report
    assert report["rejected"] == 0
    after = await _device_by_name(client, "FW-01")
    for key in ("status", "topology_type", "field_data", "poll_interval_seconds"):
        assert after[key] == before[key]


# An update row says what the device then holds (issue #2336) ------------------

_ON_FIREWALL_NAMES_OTHER = (
    "the device is on template 'Firewall' and the row names 'Other'; "
    "an import cannot move a device to another template"
)


def _import_body(items: list[dict], fmt: str, columns: list[str]) -> bytes:
    """The rows as a JSON import, or as a CSV one with the export's `columns`."""
    if fmt == "json":
        return json.dumps(items).encode()
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=columns)
    writer.writeheader()
    for item in items:
        writer.writerow(
            {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in item.items()}
        )
    return out.getvalue().encode()


async def _import_rows(client, items: list[dict], fmt: str, dry_run: bool) -> dict:
    body = _import_body(items, fmt, DEVICE_CSV_COLUMNS)
    resp = await client.post(
        "/devices/import",
        params={"format": fmt, "dry_run": "true" if dry_run else "false"},
        files={"file": (f"d.{fmt}", io.BytesIO(body), "text/plain")},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_a_device_row_that_names_another_template_is_rejected(client, fmt, dry_run):
    """The row was reported as `update` and the device kept its template. The other
    rows of the file go through, one on the device's own template among them, and the
    refused device keeps every value, the ones the row does carry included."""
    template = await _create_template(client, name="Firewall")
    await _create_template(client, name="Other")
    await _create_device_with_poll(client, template["id"], name="FW-01")
    await _create_device(client, template["id"], name="FW-02")
    before = {n: await _device_by_name(client, n) for n in ("FW-01", "FW-02")}
    items = [
        {
            "name": "FW-01",
            "template_name": "Other",
            "topology_type": "CLOUD",
            "status": "OFFLINE",
            "field_data": {"model": "moved"},
            "poll_interval_seconds": 90,
        },
        {"name": "FW-02", "template_name": "Firewall", "status": "MAINTENANCE"},
        {
            "name": "NEW-01",
            "template_name": "Other",
            "topology_type": "PHYSICAL",
            "field_data": {"model": "X"},
        },
        # A device the file itself put on Other: the rule reads the row's own device.
        {"name": "NEW-01", "template_name": "Firewall"},
    ]
    report = await _import_rows(client, items, fmt, dry_run)
    assert [(r["identity"], r["action"], r["reason"]) for r in report["rows"]] == [
        ("FW-01", "reject", _ON_FIREWALL_NAMES_OTHER),
        ("FW-02", "update", None),
        ("NEW-01", "create", None),
        (
            "NEW-01",
            "reject",
            "the device is on template 'Other' and the row names 'Firewall'; "
            "an import cannot move a device to another template",
        ),
    ]
    assert (report["updated"], report["created"], report["rejected"]) == (1, 1, 2)
    assert await _device_by_name(client, "FW-01") == before["FW-01"]
    names = {d["name"] for d in (await client.get("/devices")).json()["items"]}
    if dry_run:
        assert names == {"FW-01", "FW-02"}
        assert await _device_by_name(client, "FW-02") == before["FW-02"]
    else:
        assert names == {"FW-01", "FW-02", "NEW-01"}
        assert (await _device_by_name(client, "FW-02"))["status"] == "MAINTENANCE"
        assert (await _device_by_name(client, "NEW-01"))["template_name"] == "Other"


@pytest.mark.asyncio
async def test_a_two_column_csv_that_names_another_template_is_rejected(client):
    """The issue's own file."""
    template = await _create_template(client, name="Firewall")
    await _create_template(client, name="Other")
    await _create_device(client, template["id"], name="FW-01")
    before = await _device_by_name(client, "FW-01")
    report = await _import(client, b"name,template_name\nFW-01,Other\n", "csv")
    assert report["rows"] == [
        {
            "row": 0,
            "action": "reject",
            "identity": "FW-01",
            "reason": _ON_FIREWALL_NAMES_OTHER,
        }
    ]
    assert (report["updated"], report["rejected"]) == (0, 1)
    assert await _device_by_name(client, "FW-01") == before


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_an_export_names_the_template_a_device_is_on_whatever_its_outer_spaces(
    client, fmt, dry_run
):
    """The API stores a template name with an outer space as sent, and the export writes
    it so, one of nothing but spaces included. The import reads the name as written
    first, so the export of a device on `Twin ` is an update beside a template `Twin`; a
    name no template has as written is still trimmed. The name of nothing but spaces is a
    row stored before the API refused one (INV-COL-8)."""
    for index, name in enumerate(["Twin", "Twin ", " Lone", "  "]):
        with before_blank_names_were_refused():
            template = await _create_template(client, name=name)
        await _create_device(client, template["id"], name=f"FW-{index}")
    exported = await client.get("/devices/export", params={"format": fmt})
    assert exported.status_code == 200, exported.text
    resp = await client.post(
        "/devices/import",
        params={"format": fmt, "dry_run": "true" if dry_run else "false"},
        files={"file": (f"d.{fmt}", io.BytesIO(exported.content), "text/plain")},
    )
    assert resp.status_code == 200, resp.text
    assert [(r["identity"], r["action"], r["reason"]) for r in resp.json()["rows"]] == [
        ("FW-0", "update", None),
        ("FW-1", "update", None),
        ("FW-2", "update", None),
        ("FW-3", "update", None),
    ]
    trimmed = [{"name": "FW-0", "template_name": "  Twin "}]
    report = await _import_rows(client, trimmed, fmt, dry_run)
    assert [(r["action"], r["reason"]) for r in report["rows"]] == [("update", None)]


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_a_row_names_the_template_with_its_name_as_written_then_trimmed(client, fmt, dry_run):
    """Beside `Twin`, `Twin `, and ` Lone`, each way to write a name finds one template
    or none, on a new device and on an existing one, and a row that finds another
    template than the device's is rejected with both names as stored (issue #2336)."""
    on = {}
    for name in ["Twin", "Twin ", " Lone"]:
        template = await _create_template(client, name=name)
        on[name] = f"on {name.strip()} {len(on)}"
        await _create_device(client, template["id"], name=on[name])
    finds = {
        "Twin": "Twin",
        "Twin ": "Twin ",
        " Twin": "Twin",
        " Twin ": "Twin",
        " Lone": " Lone",
        "Lone": None,
        "twin": None,
        "  ": None,
    }
    items, expected, created = [], [], {}
    for index, (written, found) in enumerate(finds.items()):
        trimmed = written.strip()
        missing = (
            f"template not found by name: {trimmed!r}"
            if trimmed
            else "missing required field: template_name"
        )
        new = f"new {index}"
        items.append(
            {
                "name": new,
                "template_name": written,
                "topology_type": "PHYSICAL",
                "field_data": {"model": "X"},
            }
        )
        expected.append((new, "create", None) if found else (new, "reject", missing))
        if found:
            created[new] = found
        for stored, device in on.items():
            items.append({"name": device, "template_name": written})
            if found is None:
                expected.append((device, "reject", missing))
            elif found == stored:
                expected.append((device, "update", None))
            else:
                moved = (
                    f"the device is on template '{stored}' and the row names '{found}'; "
                    "an import cannot move a device to another template"
                )
                expected.append((device, "reject", moved))
    report = await _import_rows(client, items, fmt, dry_run)
    assert [(r["identity"], r["action"], r["reason"]) for r in report["rows"]] == expected
    devices = (await client.get("/devices")).json()["items"]
    assert {d["name"]: d["template_name"] for d in devices} == {
        **{device: stored for stored, device in on.items()},
        **({} if dry_run else created),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", [None, ""], ids=["null", "empty"])
async def test_an_update_rows_null_or_empty_key_takes_its_fields_default(client, sent):
    """The one value an update row carries that the device does not then hold
    (INV-FIELD-2): a key whose field has a default; one whose field has none is stored
    as sent (INV-FIELD-7)."""
    fields = [
        {"key": "rack", "label": "Rack", "type": "string", "default": "R1"},
        {"key": "note", "label": "Note", "type": "string"},
    ]
    template = await client.post(
        "/templates",
        json={
            "name": "Defaults",
            "driver_id": await _create_driver(client),
            "vendor": "V",
            "model": "M",
            "sections": [{"name": "S", "fields": fields}],
        },
    )
    assert template.status_code == 201, template.text
    device = {"name": "D", "template_id": template.json()["id"], "topology_type": "PHYSICAL"}
    created = await client.post("/devices", json={**device, "field_data": {"rack": "R9"}})
    assert created.status_code == 201, created.text
    row = {"name": "D", "template_name": "Defaults", "field_data": {"rack": sent, "note": sent}}
    report = await _import_rows(client, [row], "json", False)
    assert [(r["action"], r["reason"]) for r in report["rows"]] == [("update", None)]
    assert (await _device_by_name(client, "D"))["field_data"] == {"rack": "R1", "note": sent}


async def _stored_rows(model) -> list[dict]:
    """Every stored column of every row of `model`, in id order."""
    async with TestSessionLocal() as db:
        rows = await db.execute(select(model.__table__).order_by(model.__table__.c.id))
        return [dict(row) for row in rows.mappings()]


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("kind, model", [("devices", Device), ("templates", DeviceTemplate)])
async def test_an_export_imported_back_unchanged_changes_nothing_stored(
    client, kind, model, fmt, dry_run
):
    """The round trip through the real routes: each row of HERD's own file is an update,
    and every stored column but the update's own stamps is what it was; a dry run leaves
    those too. Two templates, and two devices on one template, have names that differ only
    by an outer space (issue #2377)."""
    twin = await _create_template(client, name="Twin")
    templates = [twin, await _create_template(client, name="Twin ")]
    if kind == "templates":
        full = await client.post(
            "/templates",
            json={
                "name": '=1+1, "quoted"\nsecond line',
                "driver_id": twin["driver_id"],
                "exclusive": False,
                "description": "-a, b",
                "vendor": " V",
                "model": "M ",
                "part_number": "+PN",
                "poll_interval_seconds": 300,
                "sections": [
                    {
                        "name": "S",
                        "fields": [
                            {"key": "secret", "label": "Secret", "type": "password"},
                            {
                                "key": "size",
                                "label": "Size",
                                "type": "dropdown",
                                "options": ["a", "b"],
                                "default": "b",
                            },
                        ],
                    }
                ],
            },
        )
        assert full.status_code == 201, full.text
        port = await client.post(
            "/templates", json={"name": "SFP", "template_type": "port", "sections": _ONE_SECTION}
        )
        assert port.status_code == 201, port.text
        await _create_dynamic_template(client, "Dyn", "=pve")
    for index, template in enumerate(templates):
        await _create_device(client, template["id"], name=f"FW-{index}")
        other = await client.post(
            "/devices",
            json={
                "name": f'=FW, "{index}"',
                "template_id": template["id"],
                "topology_type": "CLOUD",
                "status": "MAINTENANCE",
                "field_data": {"model": " =X ", "rack": "caf\u00e9"},
                "poll_interval_seconds": 90,
            },
        )
        assert other.status_code == 201, other.text
    await _create_device_with_poll(client, twin["id"], name="FW-0 ")
    await assert_round_trip_changes_nothing(
        client, functools.partial(_stored_rows, model), kind, fmt, dry_run
    )


# A row finds the stored row whose name it carries, and never another (issue #2377) --


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("kind, model", [("devices", Device), ("templates", DeviceTemplate)])
async def test_an_export_of_names_an_import_could_confuse_changes_nothing_stored(
    client, kind, model, fmt, dry_run
):
    """Every name of `_names_apart.NAMES` stored at once, as a device, a template, a
    template's driver, and (the blank ones apart, which its route refuses) a dynamic
    template's hypervisor. Before issue #2377 the row of `X ` was written over `X`, the
    template on the driver `X ` was moved to the driver `X`, and in CSV `'=x` was read
    as `=x`."""
    await seed_every_name(client, TestSessionLocal)
    await assert_round_trip_changes_nothing(
        client, functools.partial(_stored_rows, model), kind, fmt, dry_run
    )


def _differs(kind: str, written: str, stored: str) -> str:
    return (
        f"no {kind} is named {written!r}, but one is named {stored!r}, and the names "
        f"differ only by a space at the start or end; correct the name to update "
        f"{stored!r}, or give a new {kind} another name"
    )


_MISSING_NAME = "missing required field: name"


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("kind", ["device", "template"])
@pytest.mark.parametrize(
    "stored, rows",
    [
        (["X", "X "], [("X ", "update")]),
        (["X", "X "], [("X", "update")]),
        (["X", " X"], [(" X", "update")]),
        # As written no stored row has it, trimmed one has: whichever blank it is.
        (["X"], [("X ", "X"), (" X", "X"), ("X\t", "X"), ("\u00a0X", "X"), (" X\n ", "X")]),
        (["X", " X"], [("X ", "X")]),
        # Neither: a new row, named as the file writes it, beside a stored name that
        # differs from it by an outer space but is not the trimmed one.
        ([], [("X ", "create")]),
        (["X "], [("X", "create")]),
        (["X "], [(" X", "create")]),
        (["X"], [("x", "create"), ("X\u200b", "create")]),
        # A row the file itself created counts as stored.
        ([], [("X", "create"), ("X ", "X"), ("X", "update")]),
        ([], [("X ", "create"), ("X", "create"), ("X ", "update")]),
        # Nothing but blanks: a name only when a stored row has it as written.
        (["  "], [("  ", "update"), (" ", None)]),
        ([], [("  ", None), ("", None)]),
    ],
)
async def test_a_row_finds_the_stored_row_whose_name_it_carries_and_no_other(
    client, kind, stored, rows, fmt, dry_run
):
    """`rows` gives each row's name and what comes of it: an action, the stored name it
    is refused for, or None for a missing name. Every stored row but the ones the file
    updates keeps every value."""
    driver_id = await add_driver(client, "Drv")
    template = await add_template(client, "Base", driver_id)
    for n, name in enumerate(stored):
        if kind == "device":
            await add_device(client, name, template["id"], n)
        else:
            await add_template(client, name, driver_id, mark=str(n))
    if kind == "device":
        model, column, value = Device, "poll_interval_seconds", 999
        columns = {"template_name": "Base", "topology_type": "CLOUD", column: value}
    else:
        model, column, value = DeviceTemplate, "description", "from the file"
        columns = {"driver_name": "Drv", "vendor": "V", "model": "M", column: value}
        columns["sections"] = _ONE_SECTION
    before = {row["name"]: row for row in await _stored_rows(model)}
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=["name", *columns])
    writer.writeheader()
    items = [{"name": name, **columns} for name, _ in rows]
    for item in items:
        writer.writerow({k: json.dumps(v) if isinstance(v, list) else v for k, v in item.items()})
    content = json.dumps(items) if fmt == "json" else out.getvalue()

    report = await import_file(client, f"{kind}s", content.encode(), fmt, dry_run)

    expected = []
    for name, outcome in rows:
        if outcome is None:
            expected.append((None, "reject", _MISSING_NAME))
        elif outcome in ("create", "update"):
            expected.append((name, outcome, None))
        else:
            expected.append((name, "reject", _differs(kind, name, outcome)))
    assert [(r["identity"], r["action"], r["reason"]) for r in report] == expected
    after = {row["name"]: row for row in await _stored_rows(model)}
    if dry_run:
        assert after == before
        return
    written = {name for name, outcome in rows if outcome in ("create", "update")}
    assert set(after) == set(before) | written
    assert {name for name, row in after.items() if row[column] == value} == written
    for name in set(before) - written:
        assert after[name] == before[name]


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("reference", ["driver", "hypervisor"])
async def test_a_template_row_names_its_driver_and_hypervisor_as_written_then_trimmed(
    client, reference, fmt, dry_run
):
    """The rule of a device row's `template_name` (INV-BULK-9), for both references of a
    template row, on a template that is on neither: a name finds the driver or
    hypervisor that has it as written, else the one that has it trimmed, else none."""
    recipe = await add_driver(client, "Recipe", "Hypervisor")
    ids, names = {}, ["Start", "Twin", "Twin ", " Lone"]
    for name in names:
        if reference == "driver":
            ids[name] = await add_driver(client, name)
        else:
            ids[name] = await add_hypervisor(TestSessionLocal, name)
    finds = {
        "Twin": "Twin",
        "Twin ": "Twin ",
        " Twin": "Twin",
        " Lone": " Lone",
        "Lone": None,
        "twin": None,
        "  ": "Start",  # an empty reference on an update row keeps the stored one
    }
    items, expected = [], []
    for n, (written, found) in enumerate(finds.items()):
        if reference == "driver":
            await add_template(client, f"T{n}", ids["Start"])
        else:
            more = {"template_type": "dynamic", "hypervisor_id": ids["Start"]}
            await add_template(client, f"T{n}", recipe, **more)
        items.append({"name": f"T{n}", f"{reference}_name": written})
        reason = None if found else f"{reference} not found by name: {written.strip()!r}"
        expected.append(("update" if found else "reject", reason))
    lines = [f"name,{reference}_name", *(",".join(item.values()) for item in items)]
    content = json.dumps(items) if fmt == "json" else "\n".join(lines)
    report = await import_file(client, "templates", content.encode(), fmt, dry_run)
    assert [(r["action"], r["reason"]) for r in report] == expected
    held = {r["name"]: str(r[f"{reference}_id"]) for r in await _stored_rows(DeviceTemplate)}
    for n, found in enumerate(finds.values()):
        assert held[f"T{n}"] == ids["Start" if dry_run or found is None else found]


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("existing", [True, False], ids=["update", "create"])
async def test_a_template_poll_interval_with_a_fraction_is_rejected_never_cut(
    client, existing, dry_run
):
    """INV-BULK-28: a JSON number with a fraction is rejected as text with one is, a CSV
    cell among it, and as a device row's is; it was cut to the whole number under it and
    the row reported as written. A whole number, written 90.0 too, is stored."""
    await _create_named_driver(client, "Mgmt", "Management")
    base = {"driver_name": "Mgmt", "vendor": "V", "model": "M", "sections": _ONE_SECTION}
    names = ["number", "text", "whole"]
    if existing:
        seeded = [{**base, "name": n, "poll_interval_seconds": 60} for n in names]
        assert (await _post_import(client, "templates", seeded, dry_run=False))["created"] == 3
    not_whole = "poll_interval_seconds: must be a whole number"
    items = [
        {**base, "name": "number", "poll_interval_seconds": 90.5},
        {**base, "name": "text", "poll_interval_seconds": "90.5"},
        {**base, "name": "whole", "poll_interval_seconds": 90.0},
    ]
    report = await _post_import(client, "templates", items, dry_run=dry_run)
    assert [(r["action"], r["reason"]) for r in report["rows"]] == [
        ("reject", not_whole),
        ("reject", not_whole),
        ("update" if existing else "create", None),
    ]
    resp = await client.post(
        "/templates/import",
        params={"format": "csv", "dry_run": "true" if dry_run else "false"},
        files={
            "file": ("t.csv", io.BytesIO(b"name,poll_interval_seconds\ntext,90.5\n"), "text/csv")
        },
    )
    assert [(r["action"], r["reason"]) for r in resp.json()["rows"]] == [("reject", not_whole)]
    stored = {r["name"]: r["poll_interval_seconds"] for r in await _stored_rows(DeviceTemplate)}
    held = dict.fromkeys(names, 60) if existing else {}
    assert stored == (held if dry_run else {**held, "whole": 90})


# A template row says what the template then holds (issue #2397) ----------------


async def _template_records(client) -> dict[str, dict]:
    """Every stored template as its export record, by name: every column a row can carry."""
    resp = await client.get("/templates/export", params={"format": "json"})
    assert resp.status_code == 200, resp.text
    return {item["name"]: item for item in resp.json()["items"]}


async def _import_templates(client, items: list[dict], fmt: str, dry_run: bool) -> list[tuple]:
    body = _import_body(items, fmt, TEMPLATE_CSV_COLUMNS)
    rows = await import_file(client, "templates", body, fmt, dry_run)
    return [(r["identity"], r["action"], r["reason"]) for r in rows]


def _one_field_section(key: str) -> list[dict]:
    """A sections list as the template schema stores it."""
    field = {"key": key, "label": "L", "type": "string", "required": False}
    return [{"name": "S", "fields": [{**field, "default": None, "options": None}]}]


_NUL_REASON = "Value holds a NUL character, which no database column takes"
_TOO_LONG_REASON = "String should have at most 255 characters"
_NOT_A_TYPE_REASON = "template_type: Input should be 'device', 'port' or 'dynamic'"
_NOT_A_BOOLEAN_REASON = "exclusive: must be true, yes, y, or 1, or else false, no, n, or 0"
_NOT_WHOLE_REASON = "poll_interval_seconds: must be a whole number"

# Each column: the value that fits, one that does not and its reason, and what a new
# template with no value holds (`_needs` with the reason when it must have one).


def _needs(reason: str) -> tuple[str, str]:
    return ("needs", reason)


_TEMPLATE_CELLS = {
    "template_type": ("device", "switch", _NOT_A_TYPE_REASON, "device"),
    "driver_name": (
        "Other",
        "Nope",
        "driver not found by name: 'Nope'",
        _needs("row: Value error, Device templates must have a driver"),
    ),
    "hypervisor_name": (
        "hv-other",
        "Nope",
        "hypervisor not found by name: 'Nope'",
        _needs("row: Value error, Dynamic templates must have a hypervisor"),
    ),
    "exclusive": (False, "banana", _NOT_A_BOOLEAN_REASON, True),
    "icon": ("new", "a\0b", f"icon: {_NUL_REASON}", None),
    "description": ("new", "a\0b", f"description: {_NUL_REASON}", None),
    "vendor": (
        "new",
        "x" * 256,
        f"vendor: {_TOO_LONG_REASON}",
        _needs("row: Value error, vendor is required for device templates"),
    ),
    "model": (
        "new",
        "x" * 256,
        f"model: {_TOO_LONG_REASON}",
        _needs("row: Value error, model is required for device templates"),
    ),
    "part_number": ("new", "x" * 256, f"part_number: {_TOO_LONG_REASON}", None),
    "sections": (
        _one_field_section("new"),
        {},
        "sections: Input should be a valid list",
        _needs("row: Value error, At least one section is required"),
    ),
    "poll_interval_seconds": (90, "90.5", _NOT_WHOLE_REASON, None),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("existing", [True, False], ids=["update", "create"])
async def test_a_template_row_and_the_template_then_stored_agree_for_every_column(
    client, existing, fmt, dry_run
):
    """One file with four rows for each column: a value that fits, one that does not, an
    empty cell, and no cell. A row reported as written is held whole by its template, with
    no other column moved; a rejected one changed nothing; a dry run says the same."""
    assert set(_TEMPLATE_CELLS) == set(TEMPLATE_CSV_COLUMNS) - {"name"}
    for name, kind in (
        ("Mgmt", "Management"),
        ("Other", "Management"),
        ("Recipe", "Hypervisor"),
    ):
        await add_driver(client, name, kind)
    for name in ("hv", "hv-other"):
        await add_hypervisor(TestSessionLocal, name)
    device = {
        "template_type": "device",
        "driver_name": "Mgmt",
        "hypervisor_name": None,
        "exclusive": True,
        "icon": "old",
        "description": "old",
        "vendor": "old",
        "model": "old",
        "part_number": "old",
        "sections": _one_field_section("old"),
        "poll_interval_seconds": 60,
    }
    dynamic = {
        **device,
        "template_type": "dynamic",
        "driver_name": "Recipe",
        "hypervisor_name": "hv",
    }
    seeded, items, expected, held = [], [], [], {}
    for column, (fits, unfit, reason, default) in _TEMPLATE_CELLS.items():
        base = dynamic if column == "hypervisor_name" else device
        for case in ("fits", "unfit", "empty", "absent"):
            name = f"{column} {case}"
            full = {"name": name, **base}
            row = {"name": name} if existing else {k: v for k, v in full.items() if k != column}
            if case != "absent":
                row[column] = {"fits": fits, "unfit": unfit, "empty": ""}[case]
            items.append(row)
            if existing:
                seeded.append(full)
                held[name] = full
            written = {**full, column: fits} if case == "fits" else full
            refused = reason if case == "unfit" else None
            if case in ("empty", "absent") and not existing:
                if isinstance(default, tuple):
                    refused = default[1]
                else:
                    written = {**full, column: default}
            if refused is not None:
                expected.append((name, "reject", refused))
                continue
            expected.append((name, "update" if existing else "create", None))
            if not dry_run:
                held[name] = written
    if existing:
        made = await _import_templates(client, seeded, "json", False)
        assert made == [(row["name"], "create", None) for row in seeded]
    assert await _import_templates(client, items, fmt, dry_run) == expected
    assert await _template_records(client) == held


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_a_template_row_that_carries_another_type_is_rejected(client, fmt, dry_run):
    """The type cannot change after the create: the row was reported as `update` and the
    template kept its type. None of the refused row's other values are written; a row that
    carries the template's own type, or none, goes through."""
    await add_driver(client, "Mgmt")
    await add_driver(client, "Recipe", "Hypervisor")
    await add_hypervisor(TestSessionLocal, "hv")
    of_type = {
        "device": {"driver_name": "Mgmt", "vendor": "V", "model": "M"},
        "port": {},
        "dynamic": {"driver_name": "Recipe", "hypervisor_name": "hv"},
    }
    seeded = [
        {
            "name": f"{stored} {named}",
            "template_type": stored,
            "description": "old",
            "sections": _ONE_SECTION,
            **more,
        }
        for stored, more in of_type.items()
        for named in ("device", "port", "dynamic", "")
    ]
    made = await _import_templates(client, seeded, "json", False)
    assert [action for _, action, _ in made] == ["create"] * len(seeded)
    held = await _template_records(client)
    items, expected = [], []
    for name in held:
        stored, named = name.split(" ")
        items.append({"name": name, "template_type": named, "description": "new"})
        if named in (stored, ""):
            expected.append((name, "update", None))
            if not dry_run:
                held[name] = {**held[name], "description": "new"}
        else:
            reason = (
                f"the template is of type '{stored}' and the row says '{named}'; "
                "an import cannot change a template's type"
            )
            expected.append((name, "reject", reason))
    assert await _import_templates(client, items, fmt, dry_run) == expected
    assert await _template_records(client) == held


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("existing", [True, False], ids=["update", "create"])
async def test_a_template_cell_that_is_not_of_its_columns_type_rejects_the_row(
    client, existing, dry_run
):
    """JSON values that Python holds false were read as "not given": a new template was
    created without the row's icon, and an update row's empty object for `sections` was
    dropped. Only an absent, null, or empty cell is not given; `sections` that a JSON text
    or a CSV cell holds is judged as the value it is."""
    await add_driver(client, "Mgmt")
    base = {
        "driver_name": "Mgmt",
        "vendor": "V",
        "model": "M",
        "description": "old",
        "sections": _ONE_SECTION,
    }
    not_text = "Input should be a valid string"
    not_list = "sections: Input should be a valid list"
    not_json = "a JSON cell must be an object, a list, or JSON text"
    null = "sections: Value error, sections cannot be null; omit the field to leave it unchanged"
    cells = [
        (column, value, f"{column}: {not_text}")
        for column in ("icon", "description", "vendor", "model", "part_number")
        for value in (0, False, [], {})
    ]
    cells += [("template_type", value, _NOT_A_TYPE_REASON) for value in (0, False, [], {})]
    cells += [
        ("exclusive", value, _NOT_A_BOOLEAN_REASON)
        for value in ("banana", " ", "tru", "on", "off", 2, 1.0, [], {})
    ]
    cells += [("poll_interval_seconds", value, _NOT_WHOLE_REASON) for value in (90.5, " ", [], {})]
    cells += [("sections", value, not_json) for value in (0, False)]
    cells += [("sections", value, not_list) for value in ({}, "{}", '""', "0", "false")]
    cells.append(("sections", "null", null if existing else not_list))
    names = [f"T{n}" for n in range(len(cells))]
    if existing:
        seeded = [{"name": name, **base} for name in names]
        made = await _import_templates(client, seeded, "json", False)
        assert [action for _, action, _ in made] == ["create"] * len(cells)
    before = await _template_records(client)
    more = {} if existing else base
    items = [{"name": n, **more, column: value} for n, (column, value, _) in zip(names, cells)]
    items.append({"name": "good", **base, "exclusive": 0, "icon": None, "part_number": ""})
    report = await _import_templates(client, items, "json", dry_run)
    assert report[-1] == ("good", "create", None)
    assert report[:-1] == [(n, "reject", reason) for n, (_, _, reason) in zip(names, cells)]
    after = await _template_records(client)
    good = after.pop("good", None)
    assert after == before
    assert (good is None) if dry_run else (good["exclusive"] is False)


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_an_empty_sections_list_is_not_given(client, fmt, dry_run):
    """INV-BULK-30: an update row's empty list keeps the stored sections, in JSON, as JSON
    text, and in CSV alike, and its other columns are written; a new template with one is
    rejected as a new template with none is."""
    await add_driver(client, "Mgmt")
    base = {"driver_name": "Mgmt", "vendor": "V", "model": "M"}
    seeded = [{"name": n, **base, "sections": _ONE_SECTION} for n in ("list", "text")]
    await _import_templates(client, seeded, "json", False)
    held = await _template_records(client)
    items = [
        {"name": "list", "description": "new", "sections": []},
        {"name": "text", "description": "new", "sections": " [ ] "},
        {"name": "new list", **base, "sections": []},
        {"name": "new none", **base},
    ]
    missing = "row: Value error, At least one section is required"
    assert await _import_templates(client, items, fmt, dry_run) == [
        ("list", "update", None),
        ("text", "update", None),
        ("new list", "reject", missing),
        ("new none", "reject", missing),
    ]
    if not dry_run:
        held = {name: {**record, "description": "new"} for name, record in held.items()}
    assert await _template_records(client) == held


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_an_export_of_every_kind_of_template_imported_back_changes_nothing_stored(
    client, fmt, dry_run
):
    """Device, port, and dynamic templates, with and without sections, exclusive and
    shared, with and without a poll interval, are each an update that moves no stored
    column. The routes refuse a template with no sections, so all are stored directly."""
    driver_id = uuid.UUID(await add_driver(client, "Mgmt"))
    recipe_id = uuid.UUID(await add_driver(client, "Recipe", "Hypervisor"))
    hypervisor_id = uuid.UUID(await add_hypervisor(TestSessionLocal, "hv"))
    references = {
        "device": {"driver_id": driver_id},
        "port": {},
        "dynamic": {"driver_id": recipe_id, "hypervisor_id": hypervisor_id},
    }
    kinds = itertools.product(references, ([], _one_field_section("k")), (True, False), (None, 90))
    async with TestSessionLocal() as db:
        for index, (template_type, sections, exclusive, poll) in enumerate(kinds):
            db.add(
                DeviceTemplate(
                    name=f"T{index:02}",
                    template_type=template_type,
                    sections=sections,
                    exclusive=exclusive,
                    poll_interval_seconds=poll,
                    **references[template_type],
                )
            )
        await db.commit()
    assert len(await _stored_rows(DeviceTemplate)) == 24
    await assert_round_trip_changes_nothing(
        client, functools.partial(_stored_rows, DeviceTemplate), "templates", fmt, dry_run
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize(
    "column, value",
    [
        ("topology_type", "CLOUD"),
        ("status", "OFFLINE"),
        ("field_data", {"model": "Z", "rack": "Z9"}),
        ("poll_interval_seconds", 90),
    ],
)
async def test_every_device_column_an_update_row_carries_is_what_the_device_then_holds(
    client, column, value, fmt, dry_run
):
    """Each column on its own: the device holds the row's value after a commit, keeps
    its own after a dry run, and no other column moves."""
    template = await _create_template(client, name="Firewall")
    await _create_device_with_poll(client, template["id"])
    before = await _device_by_name(client, "FW-01")
    assert before[column] != value
    row = {"name": "FW-01", "template_name": "Firewall", column: value}
    report = await _import_rows(client, [row], fmt, dry_run)
    assert [(r["action"], r["reason"]) for r in report["rows"]] == [("update", None)]
    after = await _device_by_name(client, "FW-01")
    held = {k: after[k] for k in DEVICE_CSV_COLUMNS}
    kept = {k: before[k] for k in DEVICE_CSV_COLUMNS}
    assert held == (kept if dry_run else {**kept, column: value})


@pytest.mark.asyncio
async def test_a_json_key_that_is_no_device_column_is_not_read(client):
    """A CSV column that is not known is dropped (INV-BULK-6); a JSON key is not read
    either, so it neither changes the device nor rejects the row."""
    template = await _create_template(client, name="Firewall")
    await _create_device_with_poll(client, template["id"])
    before = await _device_by_name(client, "FW-01")
    row = {"name": "FW-01", "template_name": "Firewall", "template_id": str(uuid.uuid4())}
    report = await _import_rows(client, [row], "json", False)
    assert [(r["action"], r["reason"]) for r in report["rows"]] == [("update", None)]
    after = await _device_by_name(client, "FW-01")
    for key in ("template_id", *DEVICE_CSV_COLUMNS):
        assert after[key] == before[key]


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("existing", [True, False], ids=["update", "create"])
@pytest.mark.parametrize(
    "value, action, held",
    [(90.5, "reject", None), (90.0, "write", 90), (90, "write", 90)],
    ids=["fraction", "whole-float", "whole"],
)
async def test_a_device_poll_interval_with_a_fraction_is_rejected_never_cut(
    client, value, action, held, existing, dry_run
):
    """A JSON number with a fraction was cut to the whole number under it, so the row
    said 90.5 and the device held 90. CSV text with a fraction was refused already."""
    template = await _create_template(client, name="Firewall")
    if existing:
        await _create_device_with_poll(client, template["id"], name="FW-01")
    row = {
        "name": "FW-01",
        "template_name": "Firewall",
        "topology_type": "PHYSICAL",
        "field_data": {"model": "X"},
        "poll_interval_seconds": value,
    }
    report = await _import_rows(client, [row], "json", dry_run)
    if action == "reject":
        expected = ("reject", "poll_interval_seconds: must be a whole number")
    else:
        expected = ("update" if existing else "create", None)
    assert [(r["action"], r["reason"]) for r in report["rows"]] == [expected]
    devices = (await client.get("/devices")).json()["items"]
    written = action == "write" and not dry_run
    stored = [held] if written else ([60] if existing else [])
    assert [d["poll_interval_seconds"] for d in devices] == stored


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
@pytest.mark.parametrize("status", [0, False, [], {}], ids=["zero", "false", "list", "object"])
async def test_a_new_device_whose_status_is_not_a_status_is_rejected(client, status, dry_run):
    """These read as "no status" on a new device, which was then created AVAILABLE;
    an update row with one was refused already. Only an absent, null, or empty status
    is AVAILABLE."""
    await _create_template(client, name="Firewall")
    base = {
        "template_name": "Firewall",
        "topology_type": "PHYSICAL",
        "field_data": {"model": "X"},
    }
    items = [
        {**base, "name": "bad", "status": status},
        {**base, "name": "absent"},
        {**base, "name": "null", "status": None},
        {**base, "name": "empty", "status": ""},
    ]
    report = await _import_rows(client, items, "json", dry_run)
    assert [r["action"] for r in report["rows"]] == ["reject", "create", "create", "create"]
    assert report["rows"][0]["reason"].startswith("status: Input should be 'AVAILABLE'")
    devices = (await client.get("/devices")).json()["items"]
    stored = {} if dry_run else dict.fromkeys(["absent", "null", "empty"], "AVAILABLE")
    assert {d["name"]: d["status"] for d in devices} == stored


@pytest.mark.asyncio
async def test_device_import_create_without_topology_type_names_the_field(client):
    await _create_template(client, name="Firewall")
    items = [{"name": "NEW-01", "template_name": "Firewall", "field_data": {"model": "X"}}]
    report = await _import(client, json.dumps(items).encode(), "json")
    assert report["rejected"] == 1
    assert report["rows"][0]["reason"] == "missing required field: topology_type"
    assert all(d["name"] != "NEW-01" for d in (await client.get("/devices")).json()["items"])


@pytest.mark.asyncio
async def test_device_import_schema_error_reason_names_field_and_omits_input(client):
    """A schema error names the failing field and never echoes the row's
    input (str(ValidationError) carried the whole field_data)."""
    await _create_template(client, name="Firewall")
    items = [
        {
            "name": "NEW-02",
            "template_name": "Firewall",
            "topology_type": "PHYSICAL",
            "status": "BROKEN",
            "field_data": {"model": "X", "rack": "s3cret-rack"},
        }
    ]
    report = await _import(client, json.dumps(items).encode(), "json")
    assert report["rejected"] == 1
    reason = report["rows"][0]["reason"]
    assert reason.startswith("status: Input should be")
    assert "s3cret-rack" not in reason
    assert "errors.pydantic.dev" not in reason


@pytest.mark.asyncio
async def test_put_device_explicit_null_status_is_422_naming_the_field(client):
    """issue #1016: `PUT /devices/{id}` with `{"status": null}` answered 409
    "Device with name ... already exists"."""
    template = await _create_template(client, name="Firewall")
    dev = await _create_device_with_poll(client, template["id"])
    resp = await client.put(f"/devices/{dev['id']}", json={"status": None})
    assert resp.status_code == 422
    assert [e["msg"] for e in resp.json()["detail"]] == [
        "Value error, status cannot be null; omit the field to leave it unchanged"
    ]
    assert (await _device_by_name(client, "FW-01"))["status"] == "AVAILABLE"


# Dry run is a full rehearsal (issue #1017) -----------------------------------


async def _post_import(client, resource: str, items: list, *, dry_run: bool) -> dict:
    resp = await client.post(
        f"/{resource}/import",
        params={"format": "json", "dry_run": "true" if dry_run else "false"},
        files={"file": ("x.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


_ONE_SECTION = [{"name": "S", "fields": [{"key": "k", "label": "K", "type": "string"}]}]


def _without_flag(report: dict) -> dict:
    return {k: v for k, v in report.items() if k != "dry_run"}


async def _create_named_driver(client, name: str, connection_type: str) -> str:
    resp = await client.post(
        "/drivers",
        data={"name": name, "connection_type": connection_type},
        files={"file": ("driver.zip", io.BytesIO(b"PK\x03\x04test"), "application/zip")},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


@pytest.mark.asyncio
async def test_dry_run_rejects_unknown_field_data_key_like_the_commit(client):
    """The issue's first repro: dry run reported `create` for a row the
    committing import rejects in `create_device`'s validate_field_data."""
    await _create_template(client, name="Firewall")
    items = [
        {
            "name": "BOGUS-01",
            "template_name": "Firewall",
            "topology_type": "PHYSICAL",
            "field_data": {"model": "X", "bogus": 1},
        }
    ]
    dry = await _post_import(client, "devices", items, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["rows"] == [
        {"row": 0, "action": "reject", "identity": "BOGUS-01", "reason": "Unknown fields: bogus"}
    ]
    real = await _post_import(client, "devices", items, dry_run=False)
    assert real["dry_run"] is False
    assert _without_flag(dry) == _without_flag(real)


@pytest.mark.asyncio
async def test_dry_run_rejects_hypervisor_driver_on_device_template_like_the_commit(client):
    """The issue's second repro: the template-type versus driver
    connection-type rule lives in create_template, which a dry run skipped."""
    await _create_named_driver(client, "Recipe X", "Hypervisor")
    items = [
        {
            "name": "BadDevTpl",
            "template_type": "device",
            "driver_name": "Recipe X",
            "vendor": "V",
            "model": "M",
            "sections": _ONE_SECTION,
        }
    ]
    dry = await _post_import(client, "templates", items, dry_run=True)
    assert dry["rows"][0]["action"] == "reject"
    assert dry["rows"][0]["reason"] == "Device templates cannot use a Hypervisor-type driver"
    real = await _post_import(client, "templates", items, dry_run=False)
    assert _without_flag(dry) == _without_flag(real)
    templates = (await client.get("/templates")).json()["items"]
    assert all(t["name"] != "BadDevTpl" for t in templates)


@pytest.mark.asyncio
async def test_device_dry_run_report_matches_commit_row_for_row_and_writes_nothing(client):
    """A mixed file: a good create, a field-type error, a required-field
    error, a port template named in a device row, a duplicate name inside the
    file (the commit creates then updates it), and an update of an existing
    device. The dry-run report equals the committing report, and the dry run
    leaves every row, the No Pool membership included, as it was."""
    template = await _create_template(client, name="Firewall")
    existing = await _create_device(client, template["id"], name="FW-OLD")
    port_tpl = await client.post(
        "/templates",
        json={"name": "PortTpl", "template_type": "port", "sections": _ONE_SECTION},
    )
    assert port_tpl.status_code == 201, port_tpl.text
    items = [
        {"name": "OK-1", "template_name": "Firewall", "topology_type": "PHYSICAL",
         "field_data": {"model": "X"}},
        {"name": "TYPE-1", "template_name": "Firewall", "topology_type": "PHYSICAL",
         "field_data": {"model": 5}},
        {"name": "REQ-1", "template_name": "Firewall", "topology_type": "PHYSICAL",
         "field_data": {}},
        {"name": "PORT-1", "template_name": "PortTpl", "topology_type": "PHYSICAL",
         "field_data": {}},
        {"name": "OK-1", "template_name": "Firewall", "topology_type": "PHYSICAL",
         "status": "MAINTENANCE", "field_data": {"model": "Y"}},
        {"name": "FW-OLD", "template_name": "Firewall", "field_data": {"model": "Z", "bad": 1}},
        {"name": "FW-OLD", "template_name": "Firewall", "status": "MAINTENANCE"},
    ]  # fmt: skip
    before = sorted(
        (d["name"], d["status"], json.dumps(d["field_data"], sort_keys=True))
        for d in (await client.get("/devices")).json()["items"]
    )
    groups_before = (await client.get("/device-groups")).json()

    dry = await _post_import(client, "devices", items, dry_run=True)
    assert [r["action"] for r in dry["rows"]] == [
        "create", "reject", "reject", "reject", "update", "reject", "update",
    ]  # fmt: skip
    assert dry["rows"][1]["reason"] == "Field 'model' must be a string"
    assert dry["rows"][2]["reason"] == "Required field missing: model"
    assert dry["rows"][3]["reason"] == "Template is not a device template"
    assert dry["rows"][5]["reason"] == "Unknown fields: bad"

    after_dry = sorted(
        (d["name"], d["status"], json.dumps(d["field_data"], sort_keys=True))
        for d in (await client.get("/devices")).json()["items"]
    )
    assert after_dry == before
    assert (await client.get("/device-groups")).json() == groups_before

    real = await _post_import(client, "devices", items, dry_run=False)
    assert _without_flag(dry) == _without_flag(real)
    assert (await _device_by_name(client, "OK-1"))["status"] == "MAINTENANCE"
    assert (await _device_by_name(client, "FW-OLD"))["id"] == existing["id"]


@pytest.mark.asyncio
async def test_template_dry_run_duplicate_name_in_file_matches_commit(client):
    """Two rows with one new template name: the commit creates the first and
    updates it with the second, and the rehearsal must say the same."""
    items = [
        {"name": "Twice", "template_type": "port", "sections": _ONE_SECTION, "description": "one"},
        {"name": "Twice", "template_type": "port", "description": "two"},
    ]
    dry = await _post_import(client, "templates", items, dry_run=True)
    assert [r["action"] for r in dry["rows"]] == ["create", "update"]
    templates = (await client.get("/templates")).json()["items"]
    assert all(t["name"] != "Twice" for t in templates)
    real = await _post_import(client, "templates", items, dry_run=False)
    assert _without_flag(dry) == _without_flag(real)


# Dynamic templates round-trip through hypervisor_name (issue #1024) ---------

_SECRET_GET = "app.services.hypervisor_service.httpx.AsyncClient.get"
# The secrets answer for a secret no service manages (issue #1650).
_UNMANAGED = {"managed_by": None}


async def _create_hypervisor(client, name: str) -> str:
    from unittest.mock import AsyncMock, patch

    import httpx

    payload = {
        "name": name,
        "endpoint": "https://pve.example:8006",
        "hypervisor_type": "proxmox",
        "secret_id": "00000000-0000-0000-0000-0000000000aa",
    }
    with patch(_SECRET_GET, new=AsyncMock(return_value=httpx.Response(200, json=_UNMANAGED))):
        resp = await client.post("/hypervisors", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _create_dynamic_template(client, name: str, hypervisor_name: str) -> dict:
    driver_id = await _create_named_driver(client, f"Recipe for {name}", "Hypervisor")
    hid = await _create_hypervisor(client, hypervisor_name)
    resp = await client.post(
        "/templates",
        json={
            "name": name,
            "template_type": "dynamic",
            "driver_id": driver_id,
            "hypervisor_id": hid,
            "sections": _ONE_SECTION,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_export_templates_carries_hypervisor_name(client):
    await _create_dynamic_template(client, "Dyn", "pve-east")
    await _create_template(client, name="Firewall")
    items = (await client.get("/templates/export", params={"format": "json"})).json()["items"]
    by_name = {i["name"]: i for i in items}
    assert by_name["Dyn"]["hypervisor_name"] == "pve-east"
    assert "hypervisor_id" not in by_name["Dyn"]
    assert by_name["Firewall"]["hypervisor_name"] is None


@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.asyncio
async def test_dynamic_template_round_trips_into_an_instance_without_it(client, fmt):
    """Export, delete the template (the target instance never had it), and
    re-import: the dynamic template is created bound to the same hypervisor.
    The hypervisor name starts with a CSV formula trigger, so the CSV leg also
    proves the column is neutralized on export and restored on import."""
    tpl = await _create_dynamic_template(client, "Dyn", "=pve-east")
    exported = (await client.get("/templates/export", params={"format": fmt})).content
    if fmt == "csv":
        assert b"'=pve-east" in exported
    assert (await client.delete(f"/templates/{tpl['id']}")).status_code == 204

    resp = await client.post(
        "/templates/import",
        params={"format": fmt},
        files={"file": (f"t.{fmt}", io.BytesIO(exported), "text/plain")},
    )
    report = resp.json()
    assert report["rows"] == [{"row": 0, "action": "create", "identity": "Dyn", "reason": None}]
    templates = (await client.get("/templates")).json()["items"]
    created = next(t for t in templates if t["name"] == "Dyn")
    assert created["template_type"] == "dynamic"
    assert created["hypervisor_id"] == tpl["hypervisor_id"]


@pytest.mark.asyncio
async def test_template_import_rejects_unknown_hypervisor_name(client):
    await _create_named_driver(client, "Recipe Q", "Hypervisor")
    items = [
        {
            "name": "Dyn",
            "template_type": "dynamic",
            "driver_name": "Recipe Q",
            "hypervisor_name": "pve-gone",
            "sections": _ONE_SECTION,
        }
    ]
    report = await _post_import(client, "templates", items, dry_run=False)
    assert report["rows"] == [
        {
            "row": 0,
            "action": "reject",
            "identity": "Dyn",
            "reason": "hypervisor not found by name: 'pve-gone'",
        }
    ]


@pytest.mark.asyncio
async def test_template_import_hypervisor_on_device_template_is_rejected(client):
    await _create_hypervisor(client, "pve-east")
    await _create_named_driver(client, "Mgmt Q", "Management")
    items = [
        {
            "name": "DevTpl",
            "template_type": "device",
            "driver_name": "Mgmt Q",
            "hypervisor_name": "pve-east",
            "vendor": "V",
            "model": "M",
            "sections": _ONE_SECTION,
        }
    ]
    report = await _post_import(client, "templates", items, dry_run=False)
    assert report["rejected"] == 1
    assert "hypervisor_id is only valid on dynamic templates" in report["rows"][0]["reason"]


@pytest.mark.asyncio
async def test_template_reimport_moves_dynamic_template_to_named_hypervisor(client):
    tpl = await _create_dynamic_template(client, "Dyn", "pve-east")
    west = await _create_hypervisor(client, "pve-west")
    items = [{"name": "Dyn", "hypervisor_name": "pve-west"}]
    report = await _post_import(client, "templates", items, dry_run=False)
    assert report["updated"] == 1, report
    assert (await client.get(f"/templates/{tpl['id']}")).json()["hypervisor_id"] == west


# Instance devices are left out of the device export (issue #1068) -----------


async def _create_instance_device(client) -> dict:
    """A dynamic-instance device as execution makes one: a dynamic template,
    a booking's reservation id, and a request_id."""
    import uuid

    tpl = await _create_dynamic_template(client, "Dyn", "pve-east")
    resp = await client.post(
        "/devices/internal",
        headers={"X-Internal-Token": "test-token"},
        json={
            "template_id": tpl["id"],
            "reservation_id": str(uuid.uuid4()),
            "request_id": str(uuid.uuid4()),
            "field_data": {"k": "v"},
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _exported_device_names(body: bytes, fmt: str) -> list[str]:
    if fmt == "json":
        return [i["name"] for i in json.loads(body)["items"]]
    import csv

    return [row["name"] for row in csv.DictReader(io.StringIO(body.decode()))]


@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.asyncio
async def test_device_export_leaves_out_instance_devices(client, fmt):
    template = await _create_template(client, name="Firewall")
    await _create_device(client, template["id"], name="FW-01")
    instance = await _create_instance_device(client)
    listed = [d["name"] for d in (await client.get("/devices")).json()["items"]]
    assert instance["name"] in listed

    resp = await client.get("/devices/export", params={"format": fmt})
    assert resp.status_code == 200
    assert _exported_device_names(resp.content, fmt) == ["FW-01"]


@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.asyncio
async def test_device_export_reimported_on_its_own_stack_leaves_instance_device_alone(client, fmt):
    """Re-importing the export on the same stack recreates the physical device
    and writes no row over the live instance device (before #1068 its row was
    re-imported as an update)."""
    template = await _create_template(client, name="Firewall")
    fw = await _create_device(client, template["id"], name="FW-01")
    await _create_instance_device(client)
    exported = (await client.get("/devices/export", params={"format": fmt})).content
    assert (await client.delete(f"/devices/{fw['id']}")).status_code == 204

    resp = await client.post(
        "/devices/import",
        params={"format": fmt},
        files={"file": (f"d.{fmt}", io.BytesIO(exported), "text/plain")},
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["rows"] == [{"row": 0, "action": "create", "identity": "FW-01", "reason": None}]
    devices = (await client.get("/devices")).json()["items"]
    assert any(d["name"] == "FW-01" and d["field_data"].get("rack") == "A1" for d in devices)


def _field_data_nested(levels: int) -> dict:
    """A field_data `levels` levels deep (the object itself is level 1): the template's
    two keys beside a branch of objects, so the same record with that branch left out
    is one the import would store."""
    value: object = "innermost"
    for _ in range(levels - 1):
        value = {"k": value}
    return {"model": "EX3300", "rack": "B2", "deep": value}


# A fixed, old `updated_at`: any write to the row moves it.
_UNTOUCHED_AT = datetime(2020, 1, 1, 12, 0, 0)


@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("levels", [JSON_OBJECT_MAX_DEPTH + 1, 2000], ids=["64", "2000"])
@pytest.mark.asyncio
async def test_device_export_reimported_leaves_a_device_left_out_for_depth_untouched(
    client, fmt, levels
):
    """INV-BULK-29's round trip: a device whose stored field_data nests past the bound
    (seeded through the session, as a row stored before the bound was) is left out of
    the export, so importing the file back on the same stack updates every other device
    and does not touch that row: its field_data and its updated_at are as stored. A
    record carrying the value would be rejected (INV-COL-7), and one carrying it with
    keys left out would replace it (INV-BULK-12)."""
    template = await _create_template(client, name="Firewall")
    await _create_device(client, template["id"], name="FW-01")
    deep = await _create_device(client, template["id"], name="FW-02")
    stored = _field_data_nested(levels)
    async with TestSessionLocal() as session:
        row = await session.get(Device, uuid.UUID(deep["id"]))
        row.field_data = stored
        row.updated_at = _UNTOUCHED_AT
        await session.commit()

    exported = await client.get("/devices/export", params={"format": fmt})
    assert exported.status_code == 200, exported.text
    assert exported.headers["x-export-skipped"] == "1"
    resp = await client.post(
        "/devices/import",
        params={"format": fmt},
        files={"file": (f"d.{fmt}", io.BytesIO(exported.content), "text/plain")},
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    counts = (report["total"], report["created"], report["updated"], report["rejected"])
    assert counts == (1, 0, 1, 0)
    assert report["rows"] == [{"row": 0, "action": "update", "identity": "FW-01", "reason": None}]
    async with TestSessionLocal() as session:
        row = await session.get(Device, uuid.UUID(deep["id"]))
        assert row.field_data == stored
        assert row.updated_at.replace(tzinfo=None) == _UNTOUCHED_AT


@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.asyncio
async def test_device_export_with_instance_device_imports_clean_on_a_fresh_stack(client, fmt):
    """Templates then devices into a fresh stack: every device row is created
    and none is rejected. Before #1068 the instance device's row was rejected
    with `Template is not a device template`, since the dynamic template it
    names cannot hold a device."""
    template = await _create_template(client, name="Firewall")
    await _create_device(client, template["id"], name="FW-01")
    await _create_instance_device(client)
    drivers = [
        (d["name"], d["connection_type"]) for d in (await client.get("/drivers")).json()["items"]
    ]
    tmpl_export = (await client.get("/templates/export", params={"format": fmt})).content
    dev_export = (await client.get("/devices/export", params={"format": fmt})).content

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    for name, connection_type in drivers:
        await _create_named_driver(client, name, connection_type)
    await _create_hypervisor(client, "pve-east")

    tmpl_report = (
        await client.post(
            "/templates/import",
            params={"format": fmt},
            files={"file": (f"t.{fmt}", io.BytesIO(tmpl_export), "text/plain")},
        )
    ).json()
    assert tmpl_report["created"] == 2 and tmpl_report["rejected"] == 0, tmpl_report

    resp = await client.post(
        "/devices/import",
        params={"format": fmt},
        files={"file": (f"d.{fmt}", io.BytesIO(dev_export), "text/plain")},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["rows"] == [
        {"row": 0, "action": "create", "identity": "FW-01", "reason": None}
    ]


# A lone surrogate in an import file (issue #1456 class) ----------------------------
#
# The file is a multipart upload, which the shared body check passes through, and its
# JSON is parsed here: `json.loads` turns an escape such as \ud800 into a lone
# surrogate. A device name holding one made the report unencodable (a 500); one in
# `field_data` was stored, and every later read of the device could not encode it.

_SUR = chr(0xD800)  # built, so no source escape is decoded early
_NOT_TEXT = "Import file holds a lone surrogate escape, which is not valid text; fix it and retry"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "items"),
    [
        ("/devices/import", [{"name": "d" + _SUR, "template_name": "Firewall"}]),
        (
            "/devices/import",
            [
                {
                    "name": "d1",
                    "template_name": "Firewall",
                    "topology_type": "PHYSICAL",
                    "field_data": {"model": "x" + _SUR},
                }
            ],
        ),
        ("/devices/import", {"items": [], "k" + _SUR: 1}),
        ("/templates/import", [{"name": "t" + _SUR}]),
    ],
    ids=["device_name", "device_field_data", "key", "template_name"],
)
async def test_a_json_import_holding_a_lone_surrogate_is_a_fixed_422(client, path, items):
    await _create_template(client, name="Firewall")
    resp = await client.post(
        path,
        params={"format": "json"},
        files={"file": ("d.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": _NOT_TEXT}
    assert (await client.get("/devices")).json()["items"] == []
    assert [t["name"] for t in (await client.get("/templates")).json()["items"]] == ["Firewall"]


@pytest.mark.asyncio
async def test_a_csv_json_cell_holding_a_lone_surrogate_rejects_that_row_only(client):
    await _create_template(client, name="Firewall")
    body = (
        b"name,template_name,topology_type,field_data\n"
        b'd1,Firewall,PHYSICAL,"{""model"": ""x\\ud800""}"\n'
        b'd2,Firewall,PHYSICAL,"{""model"": ""ok \\ud83d\\udd11""}"\n'
    )
    report = await _import(client, body, "csv")
    assert [(r["identity"], r["action"]) for r in report["rows"]] == [
        ("d1", "reject"),
        ("d2", "create"),
    ]
    assert report["rows"][0]["reason"] == (
        "a JSON cell holds a lone surrogate escape, which is not valid text"
    )
    assert (await _device_by_name(client, "d2"))["field_data"] == {"model": "ok \U0001f511"}


@pytest.mark.asyncio
async def test_a_bulk_upload_over_the_bound_is_refused_before_any_parse(client, monkeypatch):
    """Issue #1417: `await file.read()` held the whole upload in memory several
    times over before it was parsed on the event loop."""
    from unittest.mock import patch

    from app.routers import bulk as bulk_router

    monkeypatch.setattr(bulk_router, "IMPORT_UPLOAD_BYTES", 16)
    # A payload that would be a valid import if it were parsed: the refusal must
    # come from the size bound, not from the content.
    body = json.dumps([{"name": "d1", "template_name": "Firewall"}]).encode()
    assert len(body) > 16

    # The router imports this name directly, so patching it on the service module
    # would never reach the router (issue #1417 review).
    with patch("app.routers.bulk.import_devices", side_effect=AssertionError("parsed")) as parse:
        resp = await client.post(
            "/devices/import",
            params={"format": "json"},
            files={"file": ("big.json", io.BytesIO(body), "application/json")},
        )

    assert resp.status_code == 413
    assert resp.json()["detail"] == [
        {
            "type": "body_too_large",
            "loc": ["body"],
            "msg": "Request body is larger than 16 bytes",
        }
    ]
    parse.assert_not_called()


@pytest.mark.asyncio
async def test_an_upload_at_the_bound_is_accepted(client, monkeypatch):
    from app.routers import bulk as bulk_router

    await _create_template(client, name="Firewall")
    items = (await client.get("/templates/export", params={"format": "json"})).json()["items"]
    body = json.dumps(items).encode()
    monkeypatch.setattr(bulk_router, "IMPORT_UPLOAD_BYTES", len(body))

    resp = await client.post(
        "/devices/import",
        params={"format": "json"},
        files={"file": ("d.json", io.BytesIO(body), "application/json")},
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_the_bound_is_exact_one_byte_over_is_refused(client, monkeypatch):
    """The bound is a byte count, not a chunk count: a file at the bound is
    accepted and one a single byte over it is refused."""
    from app.routers import bulk as bulk_router

    await _create_template(client, name="Firewall")
    items = (await client.get("/templates/export", params={"format": "json"})).json()["items"]
    body = json.dumps(items).encode()

    monkeypatch.setattr(bulk_router, "IMPORT_UPLOAD_BYTES", len(body))
    at_bound = await client.post(
        "/devices/import",
        params={"format": "json"},
        files={"file": ("at.json", io.BytesIO(body), "application/json")},
    )
    assert at_bound.status_code == 200, at_bound.text

    monkeypatch.setattr(bulk_router, "IMPORT_UPLOAD_BYTES", len(body) - 1)
    over = await client.post(
        "/devices/import",
        params={"format": "json"},
        files={"file": ("over.json", io.BytesIO(body), "application/json")},
    )
    assert over.status_code == 413
    assert over.json()["detail"] == [
        {
            "type": "body_too_large",
            "loc": ["body"],
            "msg": f"Request body is larger than {len(body) - 1} bytes",
        }
    ]


@pytest.mark.asyncio
async def test_the_templates_import_is_held_to_the_same_bound(client, monkeypatch):
    """INV-BULK-23 says "an import upload", which covers templates too.

    Mutation-checked: reverting `import_templates_endpoint` to
    `await file.read()` makes this fail.
    """
    from unittest.mock import patch

    from app.routers import bulk as bulk_router

    monkeypatch.setattr(bulk_router, "IMPORT_UPLOAD_BYTES", 16)
    # A valid template body, so the only thing that can refuse it is the size.
    body = json.dumps([{"name": "Firewall"}]).encode()
    assert len(body) > 16

    with patch("app.routers.bulk.import_templates", side_effect=AssertionError("parsed")) as parse:
        resp = await client.post(
            "/templates/import",
            params={"format": "json"},
            files={"file": ("big.json", io.BytesIO(body), "application/json")},
        )

    assert resp.status_code == 413
    detail = resp.json()["detail"][0]
    assert detail["type"] == "body_too_large"
    assert "Request body is larger than 16 bytes" in detail["msg"]
    parse.assert_not_called()


@pytest.mark.asyncio
async def test_the_read_asks_for_exactly_one_byte_past_the_bound(monkeypatch):
    """The bound is exact because the read asks for one byte past it.

    Mutation-checked: replacing `file.read(limit + 1)` with `file.read()` while
    keeping the length check makes this fail.
    """
    from app.routers import bulk as bulk_router

    asked: list[int] = []

    class _File:
        async def read(self, size: int = -1) -> bytes:
            asked.append(size)
            return b""

    await bulk_router._read_capped(_File(), 4096)

    assert asked == [4097]


# A JSON import the parser refuses for its shape, not its syntax (issue #1511) ------
#
# `json.loads` raises RecursionError for a document nested past CPython's C recursion
# budget and a plain ValueError (not a JSONDecodeError) for an integer literal longer
# than `sys.get_int_max_str_digits()`, 4,300 digits by default; both were 500s. The
# depth bound is the interpreter's, not HERD's: on 3.12 and 3.13 it is the C recursion
# limit, on 3.14 a C stack budget, and `sys.setrecursionlimit` moves neither. Measured
# from a script's top level, bare `json.loads` refused at about 10,000 levels on 3.12
# and 3.13 and at about 43,000 to 52,000 on the 3.14 builds tried; each figure moves a
# few levels, or a few dozen on 3.14, with the depth of the call stack it runs on. So
# no test pins a depth: `_parser_depth_bound` measures where `json.loads` first refuses
# on the running interpreter, and the boundary cases sit `_DEPTH_MARGIN` levels either
# side of it, which covers the difference between the measuring call stack and the
# route's. `_DEEP` is past every bound measured (3.12 to 3.14) and, as arrays, 200,000
# bytes.

_UNREADABLE = "Invalid JSON: the document is nested too deeply or holds a number too long to read"
_CELL_UNREADABLE = "a JSON cell is nested too deeply or holds a number too long to read"
_DEPTH_MARGIN = 500
_DEEP = 100_000
_DIGITS_AT_LIMIT = "1" * 4300
_DIGITS_OVER_LIMIT = "1" * 4301


def _nest(depth: int, inner: str = "") -> str:
    return "[" * depth + inner + "]" * depth


@functools.cache
def _parser_depth_bound() -> int:
    """The fewest nested arrays `json.loads` refuses with RecursionError here."""
    lo, hi = 1, _DEEP
    while lo < hi:
        mid = (lo + hi) // 2
        try:
            json.loads(_nest(mid))
        except RecursionError:
            hi = mid
        else:
            lo = mid + 1
    return lo


def test_the_bounds_these_tests_rest_on():
    """The preconditions, stated so a changed interpreter fails here, not obscurely."""
    assert IMPORT_JSON_UNREADABLE_DETAIL == _UNREADABLE
    assert JSON_CELL_UNREADABLE_REASON == _CELL_UNREADABLE
    assert sys.get_int_max_str_digits() == 4300
    bound = _parser_depth_bound()
    # Past the bound on this interpreter, so _DEEP is a refusal, not a parse.
    assert bound + _DEPTH_MARGIN < _DEEP
    # A CSV cell this deep (two characters a level) fits the csv module's field limit,
    # so the cell reaches json.loads rather than stopping in the CSV reader.
    assert 2 * (bound + _DEPTH_MARGIN) < csv.field_size_limit()


# Whole documents the parser refuses; each answers the one fixed detail.
_UNREADABLE_DOCS = {
    "deep_arrays": lambda bound: _nest(_DEEP),
    "deep_just_over_the_bound": lambda bound: _nest(bound + _DEPTH_MARGIN),
    "deep_objects": lambda bound: '{"a": ' * _DEEP + "1" + "}" * _DEEP,
    "deep_beside_items": lambda bound: '{"items": [], "x": ' + _nest(_DEEP) + "}",
    "long_int": lambda bound: _DIGITS_OVER_LIMIT,
    "negative_long_int": lambda bound: "-" + _DIGITS_OVER_LIMIT,
    "long_int_nested_in_a_row": lambda bound: (
        '[{"name": "d1", "field_data": {"a": [0, {"b": ' + _DIGITS_OVER_LIMIT + "}]}}]"
    ),
    "long_int_then_deep": lambda bound: "[" + _DIGITS_OVER_LIMIT + ", " + _nest(_DEEP) + "]",
    "deep_then_long_int": lambda bound: "[" + _nest(_DEEP, _DIGITS_OVER_LIMIT) + ", 1]",
}


@pytest.mark.parametrize("kind", list(_UNREADABLE_DOCS))
def test_parse_import_refuses_an_unreadable_document_with_the_fixed_detail(kind):
    doc = _UNREADABLE_DOCS[kind](_parser_depth_bound())
    with pytest.raises(HTTPException) as exc:
        parse_import(doc.encode(), "json", [])
    assert exc.value.status_code == 422
    assert exc.value.detail == _UNREADABLE


def test_parse_import_reads_a_document_just_under_the_depth_bound():
    depth = _parser_depth_bound() - _DEPTH_MARGIN
    items = parse_import(_nest(depth).encode(), "json", [])
    # Never compare the nested value itself: the comparison recurses as deep.
    assert isinstance(items, list)
    assert len(items) == 1


@pytest.mark.parametrize("sign", ["", "-"])
def test_parse_import_reads_an_integer_at_the_digit_limit(sign):
    items = parse_import(f"[{sign}{_DIGITS_AT_LIMIT}]".encode(), "json", [])
    assert items == [int(sign + _DIGITS_AT_LIMIT)]


def test_parse_import_keeps_the_decoder_position_for_a_syntax_error():
    with pytest.raises(HTTPException) as exc:
        parse_import(b"[", "json", [])
    assert exc.value.status_code == 422
    assert exc.value.detail == "Invalid JSON: Expecting value: line 1 column 2 (char 1)"


@pytest.mark.parametrize(
    "cell",
    [
        lambda bound: _nest(_DEEP),
        lambda bound: _nest(bound + _DEPTH_MARGIN),
        lambda bound: '{"model": ' + _DIGITS_OVER_LIMIT + "}",
        lambda bound: "[-" + _DIGITS_OVER_LIMIT + "]",
    ],
    ids=["deep", "deep_just_over_the_bound", "long_int", "negative_long_int"],
)
def test_a_json_cell_the_parser_refuses_raises_the_fixed_reason(cell):
    with pytest.raises(ValueError) as exc:
        _coerce_json_cell(cell(_parser_depth_bound()), {})
    # The module's fixed-reason error, never the decoder's or Python's own.
    assert type(exc.value) is _RowReasonError
    assert str(exc.value) == _CELL_UNREADABLE


def test_a_json_cell_just_under_the_bounds_still_parses():
    depth = _parser_depth_bound() - _DEPTH_MARGIN
    nested = _coerce_json_cell(_nest(depth), [])
    assert isinstance(nested, list)
    assert len(nested) == 1
    assert _coerce_json_cell("[-" + _DIGITS_AT_LIMIT + "]", []) == [-int(_DIGITS_AT_LIMIT)]


def test_a_json_cell_syntax_error_keeps_the_decoder_error():
    with pytest.raises(json.JSONDecodeError):
        _coerce_json_cell("{", {})


async def _bulk_import_row(client, path: str) -> dict:
    """One valid row for the importer at `path`, so a refusal provably wrote nothing."""
    if path == "/devices/import":
        return {
            "name": "d1",
            "template_name": "Firewall",
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "EX3300"},
        }
    driver_name = (await client.get("/drivers")).json()["items"][0]["name"]
    return {
        "name": "T2",
        "template_type": "device",
        "driver_name": driver_name,
        "vendor": "Acme",
        "model": "M1",
        "sections": TEMPLATE_PAYLOAD["sections"],
    }


async def _bulk_state(client) -> tuple[list[str], list[str]]:
    devices = sorted(d["name"] for d in (await client.get("/devices")).json()["items"])
    templates = sorted(t["name"] for t in (await client.get("/templates")).json()["items"])
    return devices, templates


# Fragments the parser refuses, placed beside the items or inside the valid row.
_UNREADABLE_FRAGMENTS = {
    "deep": lambda bound: _nest(_DEEP),
    "deep_just_over_the_bound": lambda bound: _nest(bound + _DEPTH_MARGIN),
    "long_int": lambda bound: _DIGITS_OVER_LIMIT,
    "negative_long_int": lambda bound: '[0, {"b": -' + _DIGITS_OVER_LIMIT + "}]",
    "long_int_then_deep": lambda bound: "[" + _DIGITS_OVER_LIMIT + ", " + _nest(_DEEP) + "]",
    "deep_then_long_int": lambda bound: _nest(_DEEP, _DIGITS_OVER_LIMIT),
}


def _with_fragment(row: dict, fragment: str, placement: str) -> bytes:
    row_json = json.dumps(row)
    if placement == "beside_items":
        return ('{"items": [' + row_json + '], "x": ' + fragment + "}").encode()
    return ('{"items": [' + row_json[:-1] + ', "extra": ' + fragment + "}]}").encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/devices/import", "/templates/import"])
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("fragment", list(_UNREADABLE_FRAGMENTS))
@pytest.mark.parametrize("placement", ["beside_items", "inside_a_row"])
async def test_an_unreadable_json_import_is_a_fixed_422_and_writes_nothing(
    client, path, dry_run, fragment, placement
):
    """Issue #1511: each of these answered 500 through the route."""
    await _create_template(client, name="Firewall")
    before = await _bulk_state(client)
    row = await _bulk_import_row(client, path)
    body = _with_fragment(row, _UNREADABLE_FRAGMENTS[fragment](_parser_depth_bound()), placement)
    resp = await client.post(
        path,
        params={"format": "json", "dry_run": dry_run},
        files={"file": ("d.json", io.BytesIO(body), "application/json")},
    )
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": _UNREADABLE}
    assert await _bulk_state(client) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/devices/import", "/templates/import"])
@pytest.mark.parametrize(
    "fragment",
    [
        lambda bound: _nest(bound - _DEPTH_MARGIN),
        lambda bound: "[" + _DIGITS_AT_LIMIT + ", -" + _DIGITS_AT_LIMIT + "]",
    ],
    ids=["deep_just_under_the_bound", "ints_at_the_digit_limit"],
)
async def test_a_json_import_just_under_the_parser_bounds_imports(client, path, fragment):
    """The other side of each boundary: the same file shape parses and its row lands."""
    await _create_template(client, name="Firewall")
    row = await _bulk_import_row(client, path)
    body = _with_fragment(row, fragment(_parser_depth_bound()), "beside_items")
    resp = await client.post(
        path,
        params={"format": "json"},
        files={"file": ("d.json", io.BytesIO(body), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["created"] == 1, resp.text
    devices, templates = await _bulk_state(client)
    assert row["name"] in devices + templates


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cell",
    [
        lambda bound: _nest(bound + _DEPTH_MARGIN),
        lambda bound: '{""model"": ' + _DIGITS_OVER_LIMIT + "}",
        lambda bound: '{""model"": [0, -' + _DIGITS_OVER_LIMIT + "]}",
    ],
    ids=["deep_just_over_the_bound", "long_int", "negative_long_int"],
)
async def test_a_csv_json_cell_the_parser_refuses_rejects_that_row_only(client, cell):
    """Before issue #1511 the row was rejected with Python's own exception text."""
    await _create_template(client, name="Firewall")
    body = (
        "name,template_name,topology_type,field_data\n"
        f'd1,Firewall,PHYSICAL,"{cell(_parser_depth_bound())}"\n'
        'd2,Firewall,PHYSICAL,"{""model"": ""EX3300""}"\n'
    ).encode()
    report = await _import(client, body, "csv")
    assert [(r["identity"], r["action"]) for r in report["rows"]] == [
        ("d1", "reject"),
        ("d2", "create"),
    ]
    assert report["rows"][0]["reason"] == _CELL_UNREADABLE
    assert (await _bulk_state(client))[0] == ["d2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/devices/import", "/templates/import"])
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    "text",
    [
        lambda bound: _nest(_DEEP),
        lambda bound: _nest(bound + _DEPTH_MARGIN),
        lambda bound: '{"model": ' + _DIGITS_OVER_LIMIT + "}",
        lambda bound: '[{"b": [0, -' + _DIGITS_OVER_LIMIT + "]}]",
    ],
    ids=["deep", "deep_just_over_the_bound", "long_int", "negative_long_int"],
)
async def test_a_json_string_cell_the_parser_refuses_rejects_that_row_only(
    client, path, dry_run, text
):
    """A JSON import may carry `field_data` or `sections` as a JSON string; it goes
    through the same cell parse as a CSV cell and gets the same fixed reason. The
    file itself parses, so only that row is rejected and the next is judged alone."""
    await _create_template(client, name="Firewall")
    before = await _bulk_state(client)
    good = await _bulk_import_row(client, path)
    key = "field_data" if path == "/devices/import" else "sections"
    bad = {**good, "name": "bad-row", key: text(_parser_depth_bound())}
    resp = await client.post(
        path,
        params={"format": "json", "dry_run": dry_run},
        files={
            "file": ("d.json", io.BytesIO(json.dumps([bad, good]).encode()), "application/json")
        },
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert [(r["identity"], r["action"]) for r in report["rows"]] == [
        ("bad-row", "reject"),
        (good["name"], "create"),
    ]
    assert report["rows"][0]["reason"] == _CELL_UNREADABLE
    devices, templates = await _bulk_state(client)
    if dry_run:
        assert (devices, templates) == before
    else:
        assert "bad-row" not in devices + templates
        assert good["name"] in devices + templates


# A JSON import item the row loop cannot read (issue #1573) ---------------------------
#
# An item that is not an object, or an object whose `name` is a nonzero number, true,
# or a non-empty list or object, raised AttributeError on its first `.get` or `.strip`,
# outside the per-row handling: the route answered 500, and on a committing import the
# rows before it were already written with no report saying so. A name of 0, false,
# [], or {} was read as missing. Each is now a rejected row with a fixed reason, and
# every other row is judged on its own (INV-BULK-7, INV-BULK-26).

_ROW_NOT_AN_OBJECT = "row is not an object"
_NAME_NOT_A_STRING = "name: must be a string"

_NON_OBJECTS = {
    "empty_list": [],
    "list": ["d1"],
    "string": "d1",
    "empty_string": "",
    "int": 1,
    "zero": 0,
    "float": 1.5,
    "true": True,
    "false": False,
    "null": None,
}

_NON_STRING_NAMES = {
    "int": 1,
    "zero": 0,
    "float": 1.5,
    "true": True,
    "false": False,
    "empty_list": [],
    "list": ["d1"],
    "empty_object": {},
    "object": {"name": "d1"},
}


async def _two_good_rows(client, path: str) -> list[dict]:
    row = await _bulk_import_row(client, path)
    return [{**row, "name": f"{row['name']}-a"}, {**row, "name": f"{row['name']}-b"}]


def _place(bad, good: list[dict], position: str) -> tuple[list, int]:
    """The bad item put first, between the two good rows, or last; and its index."""
    index = {"first": 0, "middle": 1, "last": 2}[position]
    items = list(good)
    items.insert(index, bad)
    return items, index


async def _post_items(client, path: str, body, *, dry_run: bool):
    return await client.post(
        path,
        params={"format": "json", "dry_run": "true" if dry_run else "false"},
        files={"file": ("x.json", io.BytesIO(json.dumps(body).encode()), "application/json")},
    )


def _expected_rows(good: list[dict], bad_index: int, reason: str) -> list[dict]:
    names = iter(g["name"] for g in good)
    return [
        {"row": i, "action": "reject", "identity": None, "reason": reason}
        if i == bad_index
        else {"row": i, "action": "create", "identity": next(names), "reason": None}
        for i in range(len(good) + 1)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/devices/import", "/templates/import"])
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("kind", list(_NON_OBJECTS))
@pytest.mark.parametrize("position", ["first", "middle", "last"])
async def test_an_item_that_is_not_an_object_is_a_rejected_row(
    client, path, dry_run, kind, position
):
    await _create_template(client, name="Firewall")
    before = await _bulk_state(client)
    good = await _two_good_rows(client, path)
    items, bad_index = _place(_NON_OBJECTS[kind], good, position)

    resp = await _post_items(client, path, items, dry_run=dry_run)

    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["rows"] == _expected_rows(good, bad_index, _ROW_NOT_AN_OBJECT)
    assert (report["total"], report["created"], report["rejected"]) == (3, 2, 1)
    assert report["dry_run"] is dry_run
    devices, templates = await _bulk_state(client)
    if dry_run:
        assert (devices, templates) == before
    else:
        assert all(g["name"] in devices + templates for g in good)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/devices/import", "/templates/import"])
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("kind", list(_NON_STRING_NAMES))
async def test_an_item_whose_name_is_not_a_string_is_a_rejected_row(client, path, dry_run, kind):
    await _create_template(client, name="Firewall")
    before = await _bulk_state(client)
    good = await _two_good_rows(client, path)
    bad = {**good[0], "name": _NON_STRING_NAMES[kind]}
    items, bad_index = _place(bad, good, "middle")

    resp = await _post_items(client, path, items, dry_run=dry_run)

    assert resp.status_code == 200, resp.text
    assert resp.json()["rows"] == _expected_rows(good, bad_index, _NAME_NOT_A_STRING)
    devices, templates = await _bulk_state(client)
    if dry_run:
        assert (devices, templates) == before
    else:
        assert all(g["name"] in devices + templates for g in good)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/devices/import", "/templates/import"])
@pytest.mark.parametrize("name", [None, "", "   "], ids=["null", "empty", "blank"])
async def test_a_null_or_empty_name_is_still_the_missing_name_reason(client, path, name):
    """The shape check passes a null name through: its reason stays the existing one."""
    await _create_template(client, name="Firewall")
    resp = await _post_items(client, path, [{"name": name}], dry_run=False)
    assert resp.status_code == 200, resp.text
    assert resp.json()["rows"] == [
        {"row": 0, "action": "reject", "identity": None, "reason": "missing required field: name"}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/devices/import", "/templates/import"])
async def test_the_items_wrapper_rejects_a_non_object_item_the_same_way(client, path):
    await _create_template(client, name="Firewall")
    good = await _two_good_rows(client, path)
    body = {"resource": "devices", "version": 1, "items": [good[0], 1, None, good[1]]}
    resp = await _post_items(client, path, body, dry_run=False)
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["identity"], r["reason"]) for r in resp.json()["rows"]] == [
        ("create", good[0]["name"], None),
        ("reject", None, _ROW_NOT_AN_OBJECT),
        ("reject", None, _ROW_NOT_AN_OBJECT),
        ("create", good[1]["name"], None),
    ]


@pytest.mark.asyncio
async def test_a_committing_import_reports_the_rows_before_a_bad_item(client):
    """The issue's partial-write case: `[<valid row>, 1]` wrote the device and then
    answered 500, so the caller could not tell what was written. The report now says
    so, and a retry of the same file reports `update` for the row that landed."""
    await _create_template(client, name="Firewall")
    good = (await _two_good_rows(client, "/devices/import"))[0]
    first = await _post_items(client, "/devices/import", [good, 1], dry_run=False)
    assert first.status_code == 200, first.text
    assert [(r["action"], r["reason"]) for r in first.json()["rows"]] == [
        ("create", None),
        ("reject", _ROW_NOT_AN_OBJECT),
    ]
    assert (await _bulk_state(client))[0] == [good["name"]]
    again = await _post_items(client, "/devices/import", [good, 1], dry_run=False)
    assert [r["action"] for r in again.json()["rows"]] == ["update", "reject"]


_NOT_A_LIST_OF_RECORDS = "JSON import must be a list of records or an object with an 'items' list"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/devices/import", "/templates/import"])
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    ("body", "detail"),
    [
        (1, _NOT_A_LIST_OF_RECORDS),
        (1.5, _NOT_A_LIST_OF_RECORDS),
        ("d1", _NOT_A_LIST_OF_RECORDS),
        (True, _NOT_A_LIST_OF_RECORDS),
        (None, _NOT_A_LIST_OF_RECORDS),
        ({}, _NOT_A_LIST_OF_RECORDS),
        ({"records": []}, _NOT_A_LIST_OF_RECORDS),
        ({"items": 1}, "'items' must be a list"),
        ({"items": "d1"}, "'items' must be a list"),
        ({"items": None}, "'items' must be a list"),
        ({"items": {"name": "d1"}}, "'items' must be a list"),
    ],
    ids=[
        "int",
        "float",
        "string",
        "bool",
        "null",
        "empty_object",
        "object_without_items",
        "items_int",
        "items_string",
        "items_null",
        "items_object",
    ],
)
async def test_a_document_that_is_not_the_expected_container_is_a_422(
    client, path, dry_run, body, detail
):
    await _create_template(client, name="Firewall")
    before = await _bulk_state(client)
    resp = await _post_items(client, path, body, dry_run=dry_run)
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": detail}
    assert await _bulk_state(client) == before


# A CSV import the csv module cannot read (issue #1574) -----------------------------
#
# The importers iterated `csv.DictReader(io.StringIO(text))` with no handler: a cell
# longer than the module's field limit (131,072 characters) or a bare carriage return
# outside quotes (a whole file with classic Mac line endings included) raised
# `csv.Error`, a 500. The shared reader `herd_common.csv_import.read_csv_rows` now
# reads every line ending, lifts the field limit for the read, and answers a fixed 422
# for anything the module still refuses.

_DEFAULT_FIELD_LIMIT = 131_072
# The template's required `model` field, as a quoted CSV cell.
_MODEL_CELL = '"{""model"": ""EX3300""}"'


async def _import_csv(client, path: str, text: str, *, dry_run: bool = False):
    return await client.post(
        path,
        params={"format": "csv", "dry_run": "true" if dry_run else "false"},
        files={"file": ("x.csv", io.BytesIO(text.encode()), "text/csv")},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [_DEFAULT_FIELD_LIMIT, _DEFAULT_FIELD_LIMIT + 1])
async def test_a_device_name_past_the_field_limit_is_judged_not_a_500(client, length):
    """The row reaches the schema, which bounds a name at 255 characters."""
    await _create_template(client, name="Firewall")
    long_name = "d" * length
    text = f"name,template_name,topology_type\n{long_name},Firewall,PHYSICAL\n"
    resp = await _import_csv(client, "/devices/import", text)
    assert resp.status_code == 200, resp.text
    [row] = resp.json()["rows"]
    assert (row["action"], row["identity"]) == ("reject", long_name)
    assert row["reason"] == "name: String should have at most 255 characters"


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
async def test_a_field_data_cell_past_the_field_limit_is_read(client, dry_run):
    await _create_template(client, name="Firewall")
    rack = "r" * (_DEFAULT_FIELD_LIMIT + 1)
    cell = json.dumps({"model": "EX3300", "rack": rack}).replace('"', '""')
    resp = await _import_csv(
        client,
        "/devices/import",
        f'name,template_name,topology_type,field_data\nd1,Firewall,PHYSICAL,"{cell}"\n',
        dry_run=dry_run,
    )
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["identity"]) for r in resp.json()["rows"]] == [("create", "d1")]
    devices = (await client.get("/devices")).json()["items"]
    if dry_run:
        assert devices == []
    else:
        assert devices[0]["field_data"]["rack"] == rack


@pytest.mark.asyncio
async def test_a_template_description_past_the_field_limit_is_read(client):
    await _create_template(client, name="Firewall")
    driver_name = (await client.get("/drivers")).json()["items"][0]["name"]
    description = "v" * (_DEFAULT_FIELD_LIMIT + 1)
    sections = json.dumps(TEMPLATE_PAYLOAD["sections"]).replace('"', '""')
    text = (
        "name,template_type,driver_name,vendor,model,sections,description\n"
        f'T2,device,{driver_name},Acme,M1,"{sections}",{description}\n'
    )
    resp = await _import_csv(client, "/templates/import", text)
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["identity"]) for r in resp.json()["rows"]] == [("create", "T2")]
    stored = next(t for t in (await client.get("/templates")).json()["items"] if t["name"] == "T2")
    assert stored["description"] == description


@pytest.mark.asyncio
async def test_a_template_with_a_large_icon_round_trips_through_csv(client):
    """The issue's round trip: a template whose icon is a data URL longer than the
    csv module's default field limit exported to CSV and could not be imported back."""
    await _create_template(client, name="Firewall")
    icon = "data:image/png;base64," + "A" * 140_000
    template = (await client.get("/templates")).json()["items"][0]
    put = await client.put(f"/templates/{template['id']}", json={"icon": icon})
    assert put.status_code == 200, put.text
    exported = await client.get("/templates/export", params={"format": "csv"})
    assert exported.status_code == 200
    assert len(exported.text) > _DEFAULT_FIELD_LIMIT

    for dry_run in (True, False):
        resp = await _import_csv(client, "/templates/import", exported.text, dry_run=dry_run)
        assert resp.status_code == 200, resp.text
        assert [(r["action"], r["identity"]) for r in resp.json()["rows"]] == [
            ("update", "Firewall")
        ]
    stored = (await client.get(f"/templates/{template['id']}")).json()
    assert stored["icon"] == icon


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
@pytest.mark.parametrize("dry_run", [True, False])
async def test_every_line_ending_imports_the_same_devices(client, ending, dry_run):
    await _create_template(client, name="Firewall")
    lines = [
        "name,template_name,topology_type,field_data",
        f"d1,Firewall,PHYSICAL,{_MODEL_CELL}",
        f"d2,Firewall,PHYSICAL,{_MODEL_CELL}",
    ]
    resp = await _import_csv(
        client, "/devices/import", ending.join(lines) + ending, dry_run=dry_run
    )
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["identity"]) for r in resp.json()["rows"]] == [
        ("create", "d1"),
        ("create", "d2"),
    ]
    assert (await _bulk_state(client))[0] == ([] if dry_run else ["d1", "d2"])


@pytest.mark.asyncio
async def test_a_bare_cr_in_an_unquoted_cell_ends_the_line(client):
    """Read the way a spreadsheet reads it: the text after the CR is a new row, and
    each part is judged on its own."""
    await _create_template(client, name="Firewall")
    resp = await _import_csv(
        client,
        "/devices/import",
        "name,template_name,topology_type,field_data\r\n"
        "d1,Fire\rwall,PHYSICAL\r\n"
        f"d2,Firewall,PHYSICAL,{_MODEL_CELL}\r\n",
    )
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["identity"], r["reason"]) for r in resp.json()["rows"]] == [
        ("reject", "d1", "template not found by name: 'Fire'"),
        ("reject", "wall", "template not found by name: 'PHYSICAL'"),
        ("create", "d2", None),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/devices/import", "/templates/import"])
@pytest.mark.parametrize(
    ("text", "rows"),
    [
        ("name,template_name\na\x00b,Firewall\n", 1),
        ('name,template_name\n"d1,Firewall\n', 1),
        ('name,template_name\nd"1,Firewall\n', 1),
        ('name,template_name\n"d"1,Firewall\n', 1),
        ("name,template_name\nd1,Firewall,extra,cells\n", 1),
        ("", 0),
        ("name,template_name\n", 0),
    ],
    ids=[
        "nul",
        "unterminated_quote",
        "quote_inside_unquoted_cell",
        "text_after_a_closing_quote",
        "extra_cells",
        "empty_file",
        "header_only",
    ],
)
async def test_csv_the_module_reads_leniently_is_judged_not_a_500(client, path, text, rows):
    await _create_template(client, name="Firewall")
    resp = await _import_csv(client, path, text)
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["total"] == len(report["rows"]) == rows


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/devices/import", "/templates/import"])
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("name,template_name_is_long\nd1,Firewall\n", 1),
        ("name,template_name\nd1,Firewall\nd2,Firewall\nlong-name-1234,Firewall\n", 4),
        ('name,template_name\n"d\r\n1",Firewall\nlong-name-1234,Firewall\n', 4),
        ("name,template_name\rd1,Firewall\rlong-name-1234,Firewall\r", 3),
    ],
    ids=["header", "fourth_line", "after_a_multiline_cell", "cr_lines"],
)
async def test_a_csv_the_module_refuses_is_a_fixed_422_and_writes_nothing(
    client, monkeypatch, path, dry_run, text, line
):
    """No input the reader is given today makes the csv module refuse it (its field
    limit is lifted to the length of the text), so the refusal is made real by
    holding the limit at 13 characters (the longest header cell, `template_name`):
    the module's own `csv.Error` then reaches the route. The good rows before the
    refused line are not written either."""
    from herd_common import csv_import

    monkeypatch.setattr(csv_import, "_field_limit_for", lambda text: 13)
    await _create_template(client, name="Firewall")
    before = await _bulk_state(client)
    resp = await _import_csv(client, path, text, dry_run=dry_run)
    assert resp.status_code == 422, resp.text
    assert resp.json() == {
        "detail": f"Invalid CSV: line {line} could not be read; fix it and retry"
    }
    assert await _bulk_state(client) == before


# The parse and the rendering run off the event loop (issue #1417) --------------------
#
# An import's decode, parse, surrogate scan, and JSON-cell decode, and an export's
# rendering, run on a bulk worker thread (`herd_common.bulk_work.run_bulk_work`), so a
# 10 MiB file no longer holds every other inventory request for the length of its
# parse. Each overlap is staged with events, never a sleep: the parse blocks on a
# `threading.Event` the test sets, and the test waits for its signal off the loop.

_OFF_LOOP_WAIT = 10.0


async def _signalled(event: threading.Event) -> bool:
    return await asyncio.to_thread(event.wait, _OFF_LOOP_WAIT)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/devices/import", "/templates/import"])
async def test_another_request_is_served_while_an_import_parse_is_held(client, monkeypatch, path):
    """The parse runs on a thread that is not the loop's, and while it is held the
    service answers another request. Mutation-checked: reading the file on the loop
    (calling `_read_device_import` or `_read_template_import` directly in place of
    `run_bulk_work`) fails this."""
    from app.services import bulk_service

    loop_thread = threading.get_ident()
    entered = threading.Event()
    release = threading.Event()
    parse_threads: list[int] = []
    real_parse = bulk_service.parse_import

    def held_parse(*args):
        parse_threads.append(threading.get_ident())
        entered.set()
        assert release.wait(_OFF_LOOP_WAIT), "the parse was never released"
        return real_parse(*args)

    monkeypatch.setattr(bulk_service, "parse_import", held_parse)
    importing = asyncio.create_task(
        client.post(
            path,
            params={"format": "json"},
            files={"file": ("f.json", io.BytesIO(b"[]"), "application/json")},
        )
    )
    try:
        assert await _signalled(entered), "the parse never started"
        health = await client.get("/health")
        assert health.status_code == 200
        assert not importing.done()
    finally:
        release.set()
    resp = await importing
    assert resp.status_code == 200, resp.text
    assert resp.json()["total"] == 0
    assert parse_threads and parse_threads[0] != loop_thread


@pytest.mark.asyncio
async def test_a_csv_json_cell_is_decoded_off_the_loop(client, monkeypatch):
    """A cell as large as the file is parsed with the file, not in the row loop.
    Mutation-checked: dropping the `_decode_json_cells` call from
    `_read_device_import` fails this (the cell is decoded on the loop)."""
    from app.services import bulk_service

    await _create_template(client, name="Firewall")
    loop_thread = threading.get_ident()
    loads_threads: list[int] = []
    real_json = bulk_service.json

    def recording_loads(text, *args, **kwargs):
        loads_threads.append(threading.get_ident())
        return real_json.loads(text, *args, **kwargs)

    monkeypatch.setattr(
        bulk_service,
        "json",
        SimpleNamespace(
            loads=recording_loads, dumps=real_json.dumps, JSONDecodeError=real_json.JSONDecodeError
        ),
    )
    text = (
        'name,template_name,topology_type,field_data\nd1,Firewall,PHYSICAL,"{""model"": ""x""}"\n'
    )
    resp = await _import_csv(client, "/devices/import", text)
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["identity"]) for r in resp.json()["rows"]] == [("create", "d1")]
    assert (await _device_by_name(client, "d1"))["field_data"] == {"model": "x"}
    assert len(loads_threads) == 1
    assert loads_threads[0] != loop_thread


def _decoder_message(text: str) -> str:
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        return str(exc)
    raise AssertionError("the text decoded")


@pytest.mark.asyncio
async def test_a_cell_decoded_with_the_file_keeps_the_outcome_the_row_loop_gave(client):
    """Each row is judged in the order it always was: a row rejected before its cell
    is read keeps that reason, and a cell that does not decode rejects only its own
    row with the decoder's message. Mutation-checked: letting `_decode_json_cells`
    raise (no `except`) fails this (the whole import fails at the first bad cell)."""
    await _create_template(client, name="Firewall")
    text = (
        "name,template_name,topology_type,field_data\n"
        "d1,Missing,PHYSICAL,{not json\n"
        ",Firewall,PHYSICAL,{not json\n"
        "d3,Firewall,PHYSICAL,{not json\n"
        'd4,Firewall,PHYSICAL,"{""model"": ""x""}"\n'
    )
    resp = await _import_csv(client, "/devices/import", text)
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["identity"], r["reason"]) for r in resp.json()["rows"]] == [
        ("reject", "d1", "template not found by name: 'Missing'"),
        ("reject", None, "missing required field: name"),
        ("reject", "d3", _decoder_message("{not json")),
        ("create", "d4", None),
    ]


@pytest.mark.asyncio
async def test_a_template_sections_cell_is_decoded_with_the_file(client, monkeypatch):
    """The template importer decodes its `sections` cells the same way, off the loop:
    a good cell creates, a bad one rejects only its row with the decoder's message.
    Mutation-checked: decoding `field_data` in `_read_template_import` in place of
    `sections` fails this (the cells are decoded on the loop)."""
    from app.services import bulk_service

    await _create_template(client, name="Firewall")
    driver_name = (await client.get("/drivers")).json()["items"][0]["name"]
    sections = json.dumps(TEMPLATE_PAYLOAD["sections"]).replace('"', '""')
    text = (
        "name,driver_name,vendor,model,sections\n"
        f'T1,{driver_name},V,M,"{sections}"\n'
        f"T2,{driver_name},V,M,[nope\n"
    )
    loop_thread = threading.get_ident()
    loads_threads: list[int] = []
    real_json = bulk_service.json

    def recording_loads(text, *args, **kwargs):
        loads_threads.append(threading.get_ident())
        return real_json.loads(text, *args, **kwargs)

    monkeypatch.setattr(
        bulk_service,
        "json",
        SimpleNamespace(
            loads=recording_loads, dumps=real_json.dumps, JSONDecodeError=real_json.JSONDecodeError
        ),
    )
    resp = await _import_csv(client, "/templates/import", text)
    monkeypatch.setattr(bulk_service, "json", real_json)
    assert len(loads_threads) == 2
    assert loop_thread not in loads_threads
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["identity"], r["reason"]) for r in resp.json()["rows"]] == [
        ("create", "T1", None),
        ("reject", "T2", _decoder_message("[nope")),
    ]
    templates = (await client.get("/templates")).json()["items"]
    t1 = next(t for t in templates if t["name"] == "T1")
    assert [f["key"] for f in t1["sections"][0]["fields"]] == ["model", "rack"]


class _RefusingExecutor(concurrent.futures.ThreadPoolExecutor):
    """A default executor that fails any work handed to it."""

    def submit(self, *args, **kwargs):
        raise AssertionError("work was handed to the default executor")


@pytest.mark.asyncio
async def test_the_import_never_takes_the_default_executor(client):
    """The default executor is the one `loop.getaddrinfo` resolves names on (issue
    #1416). Mutation-checked: `asyncio.to_thread` in `run_bulk_work` fails this."""
    await _create_template(client, name="Firewall")
    loop = asyncio.get_running_loop()
    loop.set_default_executor(_RefusingExecutor())
    try:
        report = await _import(
            client,
            json.dumps(
                [
                    {
                        "name": "d1",
                        "template_name": "Firewall",
                        "topology_type": "PHYSICAL",
                        "field_data": {"model": "x"},
                    }
                ]
            ).encode(),
            "json",
        )
    finally:
        loop.set_default_executor(concurrent.futures.ThreadPoolExecutor())
    assert [(r["action"], r["identity"]) for r in report["rows"]] == [("create", "d1")]


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["csv", "json"])
@pytest.mark.parametrize("path", ["/devices/export", "/templates/export"])
async def test_an_export_is_rendered_off_the_loop(client, monkeypatch, path, fmt):
    """The body is the one the renderer gives, built on a thread that is not the
    loop's. Mutation-checked: calling `records_to_json` and `records_to_csv` directly
    in `_export_response` fails this."""
    from app.routers import bulk as bulk_router

    template = await _create_template(client, name="Firewall")
    await _create_device(client, template["id"])
    expected = await client.get(path, params={"format": fmt})
    assert expected.status_code == 200
    loop_thread = threading.get_ident()
    render_threads: list[int] = []
    name = "records_to_json" if fmt == "json" else "records_to_csv"
    real = getattr(bulk_router, name)

    def recording(*args):
        render_threads.append(threading.get_ident())
        return real(*args)

    monkeypatch.setattr(bulk_router, name, recording)
    resp = await client.get(path, params={"format": fmt})
    assert resp.status_code == 200
    assert resp.content == expected.content
    assert resp.headers["content-disposition"] == expected.headers["content-disposition"]
    assert render_threads and render_threads[0] != loop_thread


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["csv", "json"])
async def test_the_device_export_chooses_its_records_off_the_loop(client, monkeypatch, caplog, fmt):
    """The device export's choice of records (INV-BULK-29, a walk of every stored
    field_data) runs off the event loop, in the bulk worker call that renders the body:
    the warning for the device it leaves out is logged on a thread that is not the
    loop's, inside the one worker call whose result carries the body answered, so on
    the thread the render ran on. The worker calls are seen where `run_bulk_work` hands
    every call over, anyio's `to_thread.run_sync`, not through the router's own names,
    so any wiring of the choice that keeps the property passes. Mutation-checked:
    choosing the records in `_export_response` before the worker call fails this."""
    import anyio.to_thread

    template = await _create_template(client, name="Firewall")
    await _create_device(client, template["id"], name="FW-01")
    deep = await _create_device(client, template["id"], name="FW-02")
    async with TestSessionLocal() as session:
        row = await session.get(Device, uuid.UUID(deep["id"]))
        row.field_data = _field_data_nested(JSON_OBJECT_MAX_DEPTH + 1)
        await session.commit()
    loop_thread = threading.get_ident()
    calls: list[tuple[int, object, list[logging.LogRecord]]] = []
    real_run_sync = anyio.to_thread.run_sync

    async def recording_run_sync(func, *args, **kwargs):
        def traced(*call_args):
            first = len(caplog.records)
            result = func(*call_args)
            calls.append((threading.get_ident(), result, caplog.records[first:]))
            return result

        return await real_run_sync(traced, *args, **kwargs)

    monkeypatch.setattr(anyio.to_thread, "run_sync", recording_run_sync)
    caplog.set_level(logging.INFO)
    resp = await client.get("/devices/export", params={"format": fmt})
    assert resp.status_code == 200, resp.text
    assert "FW-02" not in resp.text

    left_out = [
        r for r in caplog.records if getattr(r, "action", None) == "device_left_out_of_export"
    ]
    assert [r.device_id for r in left_out] == [deep["id"]]
    assert left_out[0].thread != loop_thread
    rendering = [
        (thread, records)
        for thread, result, records in calls
        if resp.text in (result if isinstance(result, tuple) else (result,))
    ]
    assert len(rendering) == 1
    render_thread, records_logged_in_the_call = rendering[0]
    assert render_thread != loop_thread
    assert left_out[0] in records_logged_in_the_call
    assert left_out[0].thread == render_thread


@contextlib.contextmanager
def _connections_checked_out(pooled_engine):
    """A live count of the engine's pooled connections checked out and not back."""
    count = {"out": 0, "seen": 0}

    def checkout(*_args):
        count["out"] += 1
        count["seen"] += 1

    def checkin(*_args):
        count["out"] -= 1

    pool = pooled_engine.sync_engine.pool
    event.listen(pool, "checkout", checkout)
    event.listen(pool, "checkin", checkin)
    try:
        yield count
    finally:
        event.remove(pool, "checkout", checkout)
        event.remove(pool, "checkin", checkin)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/devices/export", "/templates/export"])
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_an_export_holds_no_connection_while_it_renders(client, monkeypatch, path, fmt):
    """While the render is held on its thread, the request has given its pooled
    connection back, and the body is still the one the render gives, in both formats.
    Mutation-checked: removing the `await db.close()` from `_export_response`, or
    moving it into the JSON branch alone, fails this."""
    from app.routers import bulk as bulk_router

    template = await _create_template(client, name="Firewall")
    await _create_device(client, template["id"])
    expected = await client.get(path, params={"format": fmt})
    assert expected.status_code == 200
    entered = threading.Event()
    release = threading.Event()
    renderer = f"records_to_{fmt}"
    real = getattr(bulk_router, renderer)

    def held(*args):
        entered.set()
        assert release.wait(_OFF_LOOP_WAIT), "the render was never released"
        return real(*args)

    monkeypatch.setattr(bulk_router, renderer, held)
    with _connections_checked_out(engine) as count:
        exporting = asyncio.create_task(client.get(path, params={"format": fmt}))
        try:
            assert await _signalled(entered), "the render never started"
            held_out = count["out"]
        finally:
            release.set()
        resp = await exporting
    assert count["seen"] > 0  # the export did take a connection, and gave it back
    assert held_out == 0
    assert resp.status_code == 200
    assert resp.content == expected.content


@pytest.mark.asyncio
async def test_two_concurrent_csv_import_reads_with_long_cells_both_read():
    """Two device imports' file reads, run as the importer runs them, at once: each
    reads a cell past the csv module's default field limit, so each raises the
    process-wide limit for its read; both read their rows and the limit is back at
    its default after. The overlap of the reads themselves is staged in
    `services/common/tests/test_csv_import.py`; this suite's in-memory database is
    one shared connection, so two whole imports cannot run their rows at once here."""
    from app.services import bulk_service
    from herd_common.bulk_work import run_bulk_work

    racks = {"a1": "a" * (_DEFAULT_FIELD_LIMIT + 1), "b1": "b" * (_DEFAULT_FIELD_LIMIT + 1)}

    def raw(name: str) -> bytes:
        cell = json.dumps({"model": "EX3300", "rack": racks[name]}).replace('"', '""')
        text = f'name,template_name,topology_type,field_data\n{name},Firewall,PHYSICAL,"{cell}"\n'
        return text.encode()

    results = await asyncio.gather(
        *(run_bulk_work(bulk_service._read_device_import, raw(n), "csv") for n in racks)
    )
    for rows, name in zip(results, racks, strict=True):
        assert [row["name"] for row in rows] == [name]
        cell = rows[0]["field_data"]
        assert bulk_service._coerce_json_cell(cell, {}) == {"model": "EX3300", "rack": racks[name]}
    assert csv.field_size_limit() == _DEFAULT_FIELD_LIMIT


# However the upload is sent, the file bound holds (issue #1417) ------------------------


def _multipart(file_bytes: bytes) -> tuple[bytes, dict[str, str]]:
    """The multipart body httpx builds for one file, and its content type."""
    request = httpx.Request(
        "POST", "http://test/", files={"file": ("f.json", file_bytes, "application/json")}
    )
    return request.read(), {"content-type": request.headers["content-type"]}


async def _chunks(body: bytes, size: int = 4096):
    for start in range(0, len(body), size):
        yield body[start : start + size]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/devices/import", "/templates/import"])
async def test_a_streamed_upload_with_no_length_is_held_to_the_exact_file_bound(
    client, monkeypatch, path
):
    """Sent chunked, with no Content-Length, a file at the bound is read and one a
    byte over it is the 413 naming the bound."""
    from app.routers import bulk as bulk_router

    file_bytes = b"[" + b" " * 9000 + b"]"
    body, headers = _multipart(file_bytes)

    monkeypatch.setattr(bulk_router, "IMPORT_UPLOAD_BYTES", len(file_bytes))
    at = await client.post(path, params={"format": "json"}, content=_chunks(body), headers=headers)
    assert at.status_code == 200, at.text
    assert at.json()["total"] == 0

    monkeypatch.setattr(bulk_router, "IMPORT_UPLOAD_BYTES", len(file_bytes) - 1)
    over = await client.post(
        path, params={"format": "json"}, content=_chunks(body), headers=headers
    )
    assert over.status_code == 413, over.text
    assert over.json() == {
        "detail": [
            {
                "type": "body_too_large",
                "loc": ["body"],
                "msg": f"Request body is larger than {len(file_bytes) - 1} bytes",
            }
        ]
    }


# Fixed row reasons for failures that are not schema errors ---------------------

_ROW_SENTINEL = "sentinel-7c1f0e5a9b2d4e88"


class _RefusingDriverError(Exception):
    """Stands in for the driver error a refused statement wraps: a SQLSTATE on it,
    a constraint name on its cause, and the test's marker value in both texts. The
    reason is exactly the fixed text and the report carries no text from the
    error."""

    def __init__(self, sqlstate, constraint_name=None):
        super().__init__(f"refused: {_ROW_SENTINEL}")
        self.sqlstate = sqlstate
        cause = Exception(f"Key (name)=({_ROW_SENTINEL}) already exists")
        cause.constraint_name = constraint_name
        self.__cause__ = cause


def _refused_statement(sqlstate, constraint_name=None):
    from sqlalchemy.exc import DBAPIError

    return DBAPIError(
        "INSERT INTO devices (name, field_data) VALUES ($1::VARCHAR, $2::JSON)",
        ("bad", json.dumps({"rack": _ROW_SENTINEL})),
        _RefusingDriverError(sqlstate, constraint_name),
    )


def _assert_nothing_of_the_row_or_statement(text: str) -> None:
    assert _ROW_SENTINEL not in text
    assert "INSERT" not in text
    assert "[parameters" not in text
    assert "sqlalche.me" not in text


async def _post_resource_rows(client, resource: str, items: list, dry_run: bool = False):
    return await client.post(
        f"/{resource}/import",
        params={"format": "json", "dry_run": str(dry_run).lower()},
        files={"file": ("f.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [False, True], ids=["commit", "dry_run"])
@pytest.mark.parametrize(
    "resource, service_function",
    [
        ("devices", "create_device"),
        ("devices", "update_device"),
        ("templates", "create_template"),
        ("templates", "update_template"),
    ],
)
@pytest.mark.parametrize(
    "sqlstate, reason",
    [
        ("23505", "the database refused the row: a value that must be unique is already in use"),
        ("40001", "the database was unavailable or busy; run the import again"),
    ],
    ids=["23505", "40001"],
)
async def test_a_row_the_database_refuses_is_reported_by_its_class_through_the_route(
    client, monkeypatch, caplog, resource, service_function, dry_run, sqlstate, reason
):
    """A refusal raised out of the create or update function: the reason is exactly
    the fixed text for its SQLSTATE, the report and the log carry no text from the
    error, and the next row is judged on its own."""
    from app.services import bulk_service

    template = await _create_template(client, name="Firewall")
    updating = service_function.startswith("update")
    if resource == "devices":
        if updating:
            await _create_device(client, template["id"], name="bad")
        base = {"template_name": "Firewall", "topology_type": "PHYSICAL"}
        items = [
            {**base, "name": "bad", "field_data": {"model": "M", "rack": _ROW_SENTINEL}},
            {**base, "name": "good", "field_data": {"model": "M"}},
        ]
    else:
        if updating:
            await _create_template(client, name="bad")
        driver_name = (await client.get("/drivers")).json()["items"][0]["name"]
        base = {
            "template_type": "device",
            "driver_name": driver_name,
            "vendor": "V",
            "model": "M",
            "sections": TEMPLATE_PAYLOAD["sections"],
        }
        items = [
            {**base, "name": "bad", "description": _ROW_SENTINEL},
            {**base, "name": "good"},
        ]
    real = getattr(bulk_service, service_function)

    async def refusing(db, *args, **kwargs):
        # The schema object is the last positional argument of all four. An update names
        # no row name (it is the stored one), and only the first row is an update.
        if updating or args[-1].name == "bad":
            raise _refused_statement(sqlstate, "devices_name_key")
        return await real(db, *args, **kwargs)

    monkeypatch.setattr(bulk_service, service_function, refusing)
    caplog.set_level("INFO")
    resp = await _post_resource_rows(client, resource, items, dry_run)
    assert resp.status_code == 200, resp.text
    _assert_nothing_of_the_row_or_statement(resp.text)
    _assert_nothing_of_the_row_or_statement(caplog.text)
    rows = resp.json()["rows"]
    assert (rows[0]["action"], rows[0]["identity"]) == ("reject", "bad")
    assert rows[0]["reason"] == reason
    assert "devices_name_key" not in resp.text
    assert (rows[1]["action"], rows[1]["identity"], rows[1]["reason"]) == ("create", "good", None)
    assert f"sqlstate={sqlstate}" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resource, item, reason",
    [
        (
            "devices",
            {"template_name": 5, "topology_type": "PHYSICAL"},
            "template_name: must be a string",
        ),
        (
            "devices",
            {"template_name": "Firewall", "topology_type": "PHYSICAL", "field_data": 5},
            "a JSON cell must be an object, a list, or JSON text",
        ),
        (
            "devices",
            {
                "template_name": "Firewall",
                "topology_type": "PHYSICAL",
                "poll_interval_seconds": _ROW_SENTINEL,
            },
            "poll_interval_seconds: must be a whole number",
        ),
        (
            "devices",
            {
                "template_name": "Firewall",
                "topology_type": "PHYSICAL",
                "poll_interval_seconds": [_ROW_SENTINEL],
            },
            "poll_interval_seconds: must be a whole number",
        ),
        ("templates", {"driver_name": [_ROW_SENTINEL]}, "driver_name: must be a string"),
        ("templates", {"hypervisor_name": {"x": 1}}, "hypervisor_name: must be a string"),
        (
            "templates",
            {"sections": True, "vendor": "V", "model": "M"},
            "a JSON cell must be an object, a list, or JSON text",
        ),
        (
            "templates",
            {"sections": [], "poll_interval_seconds": "1e3" + _ROW_SENTINEL},
            "poll_interval_seconds: must be a whole number",
        ),
    ],
    ids=[
        "device-template-name-number",
        "device-field-data-number",
        "device-poll-text",
        "device-poll-list",
        "template-driver-name-list",
        "template-hypervisor-name-object",
        "template-sections-boolean",
        "template-poll-text",
    ],
)
async def test_a_cell_of_the_wrong_kind_is_rejected_with_a_fixed_reason(
    client, resource, item, reason
):
    """Each reason names the column, never its value or Python's own message."""
    await _create_template(client, name="Firewall")
    resp = await _post_resource_rows(client, resource, [{"name": "row-0", **item}])
    assert resp.status_code == 200, resp.text
    row = resp.json()["rows"][0]
    assert (row["action"], row["identity"], row["reason"]) == ("reject", "row-0", reason)
    assert _ROW_SENTINEL not in resp.text


@pytest.mark.asyncio
async def test_a_csv_poll_cell_that_is_not_a_number_is_rejected_with_a_fixed_reason(client):
    await _create_template(client, name="Firewall")
    body = (
        "name,template_name,topology_type,field_data,poll_interval_seconds\n"
        f'd1,Firewall,PHYSICAL,"{{""model"": ""M""}}",{_ROW_SENTINEL}\n'
        'd2,Firewall,PHYSICAL,"{""model"": ""M""}",60\n'
    ).encode()
    report = await _import(client, body, "csv")
    assert [(r["action"], r["reason"]) for r in report["rows"]] == [
        ("reject", "poll_interval_seconds: must be a whole number"),
        ("create", None),
    ]
    assert _ROW_SENTINEL not in json.dumps(report)


@pytest.mark.asyncio
async def test_an_unexpected_row_failure_is_reported_without_its_text(client, monkeypatch, caplog):
    """A failure of no known class keeps only the fact, and the log only its class."""
    from app.services import bulk_service

    await _create_template(client, name="Firewall")

    async def failing(*args, **kwargs):
        raise RuntimeError(f"unexpected {_ROW_SENTINEL}")

    monkeypatch.setattr(bulk_service, "create_device", failing)
    caplog.set_level("INFO")
    items = [{"name": "d1", "template_name": "Firewall", "topology_type": "PHYSICAL"}]
    report = await _import(client, json.dumps(items).encode(), "json")
    assert report["rows"][0]["reason"] == "the row could not be imported"
    assert _ROW_SENTINEL not in json.dumps(report)
    assert _ROW_SENTINEL not in caplog.text
    assert "bulk import row failed: RuntimeError" in caplog.text


# The report and the export file are exact (INV-BULK-2, -7, -13 to -16, -19) ---------


@pytest.mark.asyncio
@pytest.mark.parametrize("resource", ["devices", "templates"])
@pytest.mark.parametrize(
    "fmt, media", [("json", "application/json"), ("csv", "text/csv")], ids=["json", "csv"]
)
async def test_an_export_is_an_attachment_named_for_its_resource_and_format(
    client, resource, fmt, media
):
    resp = await client.get(f"/{resource}/export", params={"format": fmt})
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-disposition"] == f'attachment; filename="{resource}.{fmt}"'
    assert resp.headers["content-type"].split(";")[0] == media


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/devices/export"),
        ("GET", "/templates/export"),
        ("POST", "/devices/import"),
        ("POST", "/templates/import"),
    ],
)
async def test_a_format_other_than_csv_or_json_is_refused_naming_the_parameter(
    client, method, path
):
    """INV-BULK-19: the route's own query check answers, before any file is read."""
    kwargs = {"params": {"format": "xml"}}
    if method == "POST":
        kwargs["files"] = {"file": ("x.xml", io.BytesIO(b"[]"), "text/plain")}
    resp = await client.request(method, path, **kwargs)
    assert resp.status_code == 422, resp.text
    [item] = resp.json()["detail"]
    assert (item["loc"], item["type"]) == (["query", "format"], "string_pattern_mismatch")


@pytest.mark.asyncio
async def test_the_json_device_export_is_exactly_the_versioned_document(client):
    """INV-BULK-2: the parsed document is `{resource, version: 1, items}`, each record
    carrying `template_name` and each enumeration written as its value. The text is
    parsed, so whitespace and key order, which no rule promises, are not pinned."""
    template = await _create_template(client)
    await _create_device(client, template["id"], name="FW-01")
    resp = await client.get("/devices/export", params={"format": "json"})
    assert resp.status_code == 200, resp.text
    assert json.loads(resp.text) == {
        "resource": "devices",
        "version": 1,
        "items": [
            {
                "name": "FW-01",
                "template_name": "Firewall",
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "field_data": {"model": "EX3300", "rack": "A1"},
                "poll_interval_seconds": None,
            }
        ],
    }


@pytest.mark.asyncio
async def test_the_csv_device_export_writes_enumeration_values(client):
    """The CSV text is the format, so it is compared whole, and it pins only what the
    documents and RFC 4180 promise: the header in the column order
    docs/BULK_IMPORT_EXPORT.md states, CRLF line ends, enumerations written as their
    values and never quoted (INV-CSV-2), the `field_data` cell as JSON with its quotes
    doubled inside one quoted cell, and an empty cell for a null poll interval."""
    template = await _create_template(client)
    await _create_device(client, template["id"], name="FW-01")
    resp = await client.get("/devices/export", params={"format": "csv"})
    assert resp.status_code == 200, resp.text
    assert resp.text == (
        "name,template_name,topology_type,status,field_data,poll_interval_seconds\r\n"
        'FW-01,Firewall,PHYSICAL,AVAILABLE,"{""model"": ""EX3300"", ""rack"": ""A1""}",\r\n'
    )


@pytest.mark.asyncio
async def test_a_device_import_report_is_exact_and_each_row_names_its_device(client):
    """INV-BULK-7, -9: one result per row in file order, every rejected row naming the
    device it was about, and counts that add up (no importer reports `skip`)."""
    template = await _create_template(client)
    await _create_device(client, template["id"], name="FW-01")
    items = [
        {
            "name": "new-1",
            "template_name": "Firewall",
            "topology_type": "PHYSICAL",
            "field_data": {"model": "M"},
            "poll_interval_seconds": 60,
        },
        {"name": "FW-01", "template_name": "Firewall", "status": "OFFLINE"},
        {"name": "new-2", "template_name": "Firewall", "field_data": {"model": "M"}},
        {"name": "new-3", "template_name": "Nope", "topology_type": "PHYSICAL"},
        {"name": "new-4", "topology_type": "PHYSICAL"},
    ]
    report = await _post_import(client, "devices", items, dry_run=False)
    assert report == {
        "dry_run": False,
        "total": 5,
        "created": 1,
        "updated": 1,
        "skipped": 0,
        "rejected": 3,
        "rows": [
            {"row": 0, "action": "create", "identity": "new-1", "reason": None},
            {"row": 1, "action": "update", "identity": "FW-01", "reason": None},
            {
                "row": 2,
                "action": "reject",
                "identity": "new-2",
                "reason": "missing required field: topology_type",
            },
            {
                "row": 3,
                "action": "reject",
                "identity": "new-3",
                "reason": "template not found by name: 'Nope'",
            },
            {
                "row": 4,
                "action": "reject",
                "identity": "new-4",
                "reason": "missing required field: template_name",
            },
        ],
    }
    created = await _device_by_name(client, "new-1")
    assert (created["poll_interval_seconds"], created["field_data"]) == (60, {"model": "M"})
    assert (await _device_by_name(client, "FW-01"))["status"] == "OFFLINE"


async def _template_by_name(client, name: str) -> dict:
    templates = (await client.get("/templates")).json()["items"]
    return next(t for t in templates if t["name"] == name)


@pytest.mark.asyncio
async def test_a_template_import_report_is_exact_and_each_cell_lands(client):
    """INV-BULK-7, -13, -14 through a JSON file: created rows keep `exclusive` (true
    unless the row says otherwise), `icon`, `part_number`, and the poll interval; update rows apply
    the exclusive and poll cells they carry and keep the poll interval when they carry
    none; every rejected row names its template."""
    await _create_named_driver(client, "Mgmt", "Management")
    await _create_named_driver(client, "HvDrv", "Hypervisor")
    await _create_template(client, name="Firewall")
    kept = await client.post(
        "/templates",
        json={
            "name": "Keeper",
            "driver_id": (await _template_by_name(client, "Firewall"))["driver_id"],
            "vendor": "V",
            "model": "M",
            "sections": _ONE_SECTION,
            "poll_interval_seconds": 300,
        },
    )
    assert kept.status_code == 201, kept.text
    base = {"template_type": "device", "vendor": "V", "model": "M", "sections": _ONE_SECTION}
    items = [
        {
            **base,
            "name": "T-new",
            "driver_name": "Mgmt",
            "icon": "data:image/png;base64,QUJD",
            "part_number": "PN-1",
            "poll_interval_seconds": 120,
        },
        {**base, "name": "T-shared", "driver_name": "Mgmt", "exclusive": False},
        {"name": "Firewall", "exclusive": "no", "poll_interval_seconds": 90},
        {"name": "Keeper", "description": "kept poll"},
        {**base, "name": "T-nodrv", "driver_name": "Nope"},
        {**base, "name": "T-hv", "driver_name": "HvDrv"},
        {**base, "name": "T-invalid"},
    ]
    report = await _post_import(client, "templates", items, dry_run=False)
    assert report == {
        "dry_run": False,
        "total": 7,
        "created": 2,
        "updated": 2,
        "skipped": 0,
        "rejected": 3,
        "rows": [
            {"row": 0, "action": "create", "identity": "T-new", "reason": None},
            {"row": 1, "action": "create", "identity": "T-shared", "reason": None},
            {"row": 2, "action": "update", "identity": "Firewall", "reason": None},
            {"row": 3, "action": "update", "identity": "Keeper", "reason": None},
            {
                "row": 4,
                "action": "reject",
                "identity": "T-nodrv",
                "reason": "driver not found by name: 'Nope'",
            },
            {
                "row": 5,
                "action": "reject",
                "identity": "T-hv",
                "reason": "Device templates cannot use a Hypervisor-type driver",
            },
            {
                "row": 6,
                "action": "reject",
                "identity": "T-invalid",
                "reason": "row: Value error, Device templates must have a driver",
            },
        ],
    }
    new = await _template_by_name(client, "T-new")
    assert (new["exclusive"], new["icon"], new["part_number"], new["poll_interval_seconds"]) == (
        True,
        "data:image/png;base64,QUJD",
        "PN-1",
        120,
    )
    assert (await _template_by_name(client, "T-shared"))["exclusive"] is False
    updated = await _template_by_name(client, "Firewall")
    assert (updated["exclusive"], updated["poll_interval_seconds"]) == (False, 90)
    keeper = await _template_by_name(client, "Keeper")
    assert (keeper["description"], keeper["poll_interval_seconds"]) == ("kept poll", 300)


@pytest.mark.asyncio
async def test_the_csv_exclusive_cell_reads_its_truthy_words_and_an_empty_cell_as_the_default(
    client,
):
    """INV-BULK-16 through a CSV file: `1`, `true`, `yes`, and `y` in any case read
    true, `0`, `false`, `no`, and `n` false, any other non-empty cell rejects its row
    (issue #2397), and an empty cell reads true on a new template and keeps the stored
    flag on an update row."""
    await _create_named_driver(client, "Mgmt", "Management")
    driver_id = await _create_named_driver(client, "Other", "Management")
    for name, exclusive in (
        ("Upd-false", True),
        ("Upd-keep", False),
        ("Upd-true", False),
        ("Upd-other", True),
    ):
        resp = await client.post(
            "/templates",
            json={
                "name": name,
                "driver_id": driver_id,
                "vendor": "V",
                "model": "M",
                "sections": _ONE_SECTION,
                "exclusive": exclusive,
            },
        )
        assert resp.status_code == 201, resp.text
    sections = json.dumps(_ONE_SECTION).replace('"', '""')
    new_rows = {
        "C-1": "1",
        "C-TRUE": "TRUE",
        "C-Yes": "Yes",
        "C-y": "y",
        "C-no": "no",
        "C-0": "0",
        "C-False": "False",
        "C-N": " N ",
        "C-empty": "",
        "C-other": "maybe",
    }
    lines = ["name,template_type,driver_name,exclusive,vendor,model,sections"]
    lines += [f'{name},device,Mgmt,{cell},V,M,"{sections}"' for name, cell in new_rows.items()]
    lines += ["Upd-false,,,false,,,", "Upd-keep,,,,,,", "Upd-true,,,Y,,,", "Upd-other,,,flase,,,"]
    resp = await client.post(
        "/templates/import",
        params={"format": "csv", "dry_run": "false"},
        files={"file": ("t.csv", io.BytesIO("\r\n".join(lines).encode()), "text/csv")},
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert (report["created"], report["updated"], report["rejected"]) == (9, 3, 2), report
    assert [(r["identity"], r["reason"]) for r in report["rows"] if r["action"] == "reject"] == [
        ("C-other", _NOT_A_BOOLEAN_REASON),
        ("Upd-other", _NOT_A_BOOLEAN_REASON),
    ]
    stored = {t["name"]: t["exclusive"] for t in (await client.get("/templates")).json()["items"]}
    assert stored == {
        "C-1": True,
        "C-TRUE": True,
        "C-Yes": True,
        "C-y": True,
        "C-no": False,
        "C-0": False,
        "C-False": False,
        "C-N": False,
        "C-empty": True,
        "Upd-false": False,
        "Upd-keep": False,
        "Upd-true": True,
        "Upd-other": True,
    }


@pytest.mark.asyncio
async def test_a_refused_update_row_leaves_no_trace_once_a_later_row_commits(client):
    """INV-BULK-7 on the real path: the device update sets its actor stamp before the
    field check refuses the row, so only the importer's own rollback keeps that stamp
    out of the next row's commit."""
    template = await _create_template(client)
    device = await _create_device(client, template["id"], name="FW-01")
    assert (device["modified_by"], device["modified_by_name"]) == (None, None)
    items = [
        {"name": "FW-01", "template_name": "Firewall", "field_data": {"bogus": "x"}},
        {
            "name": "new-1",
            "template_name": "Firewall",
            "topology_type": "PHYSICAL",
            "field_data": {"model": "M"},
        },
    ]
    report = await _post_import(client, "devices", items, dry_run=False)
    assert [(r["action"], r["identity"], r["reason"]) for r in report["rows"]] == [
        ("reject", "FW-01", "Unknown fields: bogus"),
        ("create", "new-1", None),
    ]
    after = (await client.get(f"/devices/{device['id']}")).json()
    assert {
        k: after[k] for k in ("modified_by", "modified_by_name", "field_data", "updated_at")
    } == {k: device[k] for k in ("modified_by", "modified_by_name", "field_data", "updated_at")}
