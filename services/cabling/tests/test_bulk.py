"""Unit and functional tests for bulk import/export of topologies.

Covers: JSON and CSV export with device ids rewritten to names, JSON/CSV import
round-trip, cross-instance device-name resolution (mocked inventory call),
dry-run writing nothing, per-row error handling, unresolved device rejection,
and the existing validator rejecting an unreachable edge on import.

None of these tests are about device visibility (issue #908; see
test_visibility_oracle.py for that). The autouse `_unfiltered_visibility`
fixture below pins `resolve_caller_visibility` to always return None (the
admin, no-filter outcome), and the names an export reads from inventory to none
(test_bulk_export_names.py is about those), so it writes the stored ones. That is
exactly this suite's pre-#908 behavior and keeps every existing assertion here about
ownership, reservation locks, and validation unaffected by the new gate. The ASGI test
client below sends no Authorization header, which a real non-admin request always would;
the mock stands in for that header's absence.
"""

import asyncio
import collections
import concurrent.futures
import contextlib
import copy
import csv
import functools
import io
import itertools
import json
import sys
import threading
import uuid
from datetime import datetime
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies import get_current_user_payload
from app.main import app
from app.models.connection import Connection
from app.models.topology import Topology, TopologyVersion
from app.services.bulk_service import (
    IMPORT_JSON_UNREADABLE_DETAIL,
    IMPORT_NOT_TEXT_DETAIL,
    import_topologies,
    parse_json_topologies,
)
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tests import _topology_round_trip as lab

ADMIN_ID = str(uuid.uuid4())
ADMIN_PAYLOAD = {"sub": ADMIN_ID, "username": "admin", "role": "admin"}

USER_ID = str(uuid.uuid4())
USER_PAYLOAD = {"sub": USER_ID, "username": "user1", "role": "user"}

# A third user who owns topologies the acting user did not create (issue #464).
OTHER_ID = str(uuid.uuid4())

# The pinned per-row reject reason for a non-admin updating another user's
# topology via import (issue #464). Asserted verbatim: the "not_authorized"
# prefix is the machine-readable token consumers may key on.
NOT_OWNED_REASON = (
    "not_authorized: topology was created by another user; "
    "only its creator or an admin can update it via import"
)

# Two real device ids that exist in this instance's inventory (the cabling
# service only stores connections by device id). The resolver maps names to
# these.
DEV_A = str(uuid.uuid4())
DEV_B = str(uuid.uuid4())

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


def _override_admin():
    return ADMIN_PAYLOAD


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(autouse=True)
def _unfiltered_visibility():
    """Every test in this file predates issue #908 and is not about
    visibility; pin the new per-request lookup to the no-filter outcome so
    this suite keeps testing what it always tested. The same goes for the device
    names an export reads (issue #2442). See module docstring."""
    service = "app.services.bulk_service"
    with (
        patch(f"{service}.resolve_caller_visibility", new=AsyncMock(return_value=None)),
        patch(f"{service}.fetch_device_names", new=AsyncMock(return_value={})),
    ):
        yield


async def _override_get_db() -> AsyncSession:
    async with TestSessionLocal() as session:
        yield session


def _override_user():
    return USER_PAYLOAD


@pytest.fixture
async def admin_client():
    app.dependency_overrides[get_current_user_payload] = _override_admin
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def user_client():
    app.dependency_overrides[get_current_user_payload] = _override_user
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def _blocking(reservations):
    """Patch the reservation-lock lookup to return a fixed blocking list."""
    return patch(
        "app.services.bulk_service.find_blocking_reservations",
        new=AsyncMock(return_value=reservations),
    )


async def _count_versions() -> int:
    async with TestSessionLocal() as session:
        return len((await session.execute(select(TopologyVersion))).scalars().all())


async def _import_json(client, items, **params):
    return await client.post(
        "/topologies/import",
        params={"format": "json", **params},
        files={"file": ("t.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )


async def _seed_connection():
    """Seed a direct A-B cable so an edge between A and B is reachable."""
    async with TestSessionLocal() as session:
        session.add(
            Connection(
                device_a_id=uuid.UUID(DEV_A),
                port_a="eth0",
                device_b_id=uuid.UUID(DEV_B),
                port_b="eth0",
                created_by="seed",
            )
        )
        await session.commit()


def _canvas_with_names():
    """A canvas referencing devices by name (export/import wire format)."""
    return {
        "nodes": [
            {"id": "n1", "data": {"device": {"name": "switch-a"}, "label": "switch-a"}},
            {"id": "n2", "data": {"device": {"name": "switch-b"}, "label": "switch-b"}},
        ],
        "edges": [
            {"id": "e1", "source": "n1", "target": "n2", "data": {"layer": "L1"}},
        ],
    }


def _resolver(mapping):
    return patch(
        "app.services.bulk_service.resolve_device_names",
        new=AsyncMock(return_value=mapping),
    )


# Export ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_export_json_rewrites_device_id_to_name(admin_client):
    canvas = {
        "nodes": [
            {"id": "n1", "data": {"device": {"id": DEV_A, "name": "switch-a"}}},
        ],
        "edges": [],
    }
    create = await admin_client.post("/topologies", json={"name": "Lab"})
    tid = create.json()["id"]
    await admin_client.put(f"/topologies/{tid}", json={"canvas_data": canvas})

    resp = await admin_client.get("/topologies/export", params={"format": "json"})
    assert resp.status_code == 200
    items = resp.json()["items"]
    node = items[0]["canvas"]["nodes"][0]
    assert node["data"]["device"]["name"] == "switch-a"
    assert "id" not in node["data"]["device"]


@pytest.mark.asyncio
async def test_export_csv_flattens_edges(admin_client):
    canvas = {
        "nodes": [
            {"id": "n1", "data": {"device": {"id": DEV_A, "name": "switch-a"}}},
            {"id": "n2", "data": {"device": {"id": DEV_B, "name": "switch-b"}}},
        ],
        "edges": [{"id": "e1", "source": "n1", "target": "n2", "data": {"layer": "L1"}}],
    }
    create = await admin_client.post("/topologies", json={"name": "Lab"})
    tid = create.json()["id"]
    await admin_client.put(f"/topologies/{tid}", json={"canvas_data": canvas})

    resp = await admin_client.get("/topologies/export", params={"format": "csv"})
    assert resp.status_code == 200
    body = resp.text
    assert "topology_name,source_device,source_port,target_device" in body.splitlines()[0]
    assert "switch-a" in body
    assert "switch-b" in body
    assert "L1" in body


@pytest.mark.asyncio
async def test_export_csv_neutralizes_formula_trigger_cells(admin_client):
    """issue #910: a topology name, or a device/port name from the stored
    canvas, beginning with a formula trigger (=, +, -, @, tab, CR) must be
    neutralized in the CSV export (a leading single quote), not passed
    through for a spreadsheet to evaluate as a formula. Device and port
    names come from the canvas, not inventory, so any authenticated user who
    can name a device on their own topology controls this cell."""
    canvas = {
        "nodes": [
            {"id": "n1", "data": {"device": {"id": DEV_A, "name": "=formula-device"}}},
            {"id": "n2", "data": {"device": {"id": DEV_B, "name": "switch-b"}}},
        ],
        "edges": [
            {
                "id": "e1",
                "source": "n1",
                "target": "n2",
                "data": {"layer": "L1", "sourcePort": "+1+1", "targetPort": "eth0"},
            }
        ],
    }
    create = await admin_client.post("/topologies", json={"name": "=1+1"})
    tid = create.json()["id"]
    await admin_client.put(f"/topologies/{tid}", json={"canvas_data": canvas})

    resp = await admin_client.get("/topologies/export", params={"format": "csv"})
    assert resp.status_code == 200
    rows = list(csv.DictReader(io.StringIO(resp.text)))
    assert len(rows) == 1
    row = rows[0]
    assert row["topology_name"] == "'=1+1"
    assert row["source_device"] == "'=formula-device"
    assert row["source_port"] == "'+1+1"
    # target_device and target_port carry no trigger and are untouched.
    assert row["target_device"] == "switch-b"
    assert row["target_port"] == "eth0"


@pytest.mark.asyncio
async def test_export_then_import_csv_roundtrips_formula_name(admin_client):
    """issue #910 round trip: exporting a topology named "=1+1" and
    immediately importing that CSV back in must restore the exact original
    name, never a name still carrying the export's neutralizing quote."""
    await _seed_connection()
    canvas = {
        "nodes": [
            {"id": "n1", "data": {"device": {"id": DEV_A, "name": "switch-a"}}},
            {"id": "n2", "data": {"device": {"id": DEV_B, "name": "switch-b"}}},
        ],
        "edges": [
            {
                "id": "e1",
                "source": "n1",
                "target": "n2",
                "data": {"layer": "L1", "sourcePort": "eth0", "targetPort": "eth0"},
            }
        ],
    }
    create = await admin_client.post("/topologies", json={"name": "=1+1"})
    tid = create.json()["id"]
    await admin_client.put(f"/topologies/{tid}", json={"canvas_data": canvas})

    export_resp = await admin_client.get("/topologies/export", params={"format": "csv"})
    csv_body = export_resp.text
    # Sanity: the export really did neutralize the name; otherwise this test
    # would prove nothing about the round trip.
    assert "'=1+1" in csv_body

    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        import_resp = await admin_client.post(
            "/topologies/import",
            params={"format": "csv"},
            files={"file": ("t.csv", io.BytesIO(csv_body.encode()), "text/csv")},
        )
    assert import_resp.status_code == 200, import_resp.text
    report = import_resp.json()
    # The existing topology named "=1+1" is matched by name (bulk_service's
    # re-import-updates-in-place rule) and updated, never duplicated under a
    # still-quoted name.
    assert report["created"] + report["updated"] == 1
    assert report["rejected"] == 0

    listing = (await admin_client.get("/topologies")).json()["items"]
    assert any(t["name"] == "=1+1" for t in listing)
    assert not any(t["name"] == "'=1+1" for t in listing)


# Import ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_import_json_creates_topology(admin_client):
    await _seed_connection()
    items = [{"name": "Imported Lab", "canvas": _canvas_with_names()}]
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        resp = await admin_client.post(
            "/topologies/import",
            params={"format": "json"},
            files={"file": ("t.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
        )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["created"] == 1
    assert report["rejected"] == 0
    listing = (await admin_client.get("/topologies")).json()["items"]
    assert any(t["name"] == "Imported Lab" for t in listing)


@pytest.mark.asyncio
async def test_import_resolves_device_ids_in_canvas(admin_client):
    await _seed_connection()
    items = [{"name": "Resolved Lab", "canvas": _canvas_with_names()}]
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        await admin_client.post(
            "/topologies/import",
            params={"format": "json"},
            files={"file": ("t.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
        )
    listing = (await admin_client.get("/topologies")).json()["items"]
    tid = next(t["id"] for t in listing if t["name"] == "Resolved Lab")
    detail = (await admin_client.get(f"/topologies/{tid}")).json()
    node_ids = {n["data"]["device"].get("id") for n in detail["canvas_data"]["nodes"]}
    assert DEV_A in node_ids and DEV_B in node_ids


@pytest.mark.asyncio
async def test_import_csv_roundtrip(admin_client):
    await _seed_connection()
    csv_body = (
        "topology_name,source_device,source_port,target_device,target_port,layer\n"
        "CSV Lab,switch-a,eth0,switch-b,eth0,L1\n"
    )
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        resp = await admin_client.post(
            "/topologies/import",
            params={"format": "csv"},
            files={"file": ("t.csv", io.BytesIO(csv_body.encode()), "text/csv")},
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["created"] == 1


@pytest.mark.asyncio
async def test_dry_run_writes_nothing(admin_client):
    await _seed_connection()
    items = [{"name": "Dry Lab", "canvas": _canvas_with_names()}]
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        resp = await admin_client.post(
            "/topologies/import",
            params={"format": "json", "dry_run": "true"},
            files={"file": ("t.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
        )
    report = resp.json()
    assert report["dry_run"] is True
    assert report["created"] == 1
    listing = (await admin_client.get("/topologies")).json()["items"]
    assert all(t["name"] != "Dry Lab" for t in listing)


@pytest.mark.asyncio
async def test_unresolved_device_name_is_rejected(admin_client):
    items = [{"name": "Bad Lab", "canvas": _canvas_with_names()}]
    # Only one of two names resolves.
    with _resolver({"switch-a": DEV_A}):
        resp = await admin_client.post(
            "/topologies/import",
            params={"format": "json"},
            files={"file": ("t.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
        )
    report = resp.json()
    assert report["rejected"] == 1
    assert "unresolved device names" in report["rows"][0]["reason"]
    assert "switch-b" in report["rows"][0]["reason"]


@pytest.mark.asyncio
async def test_unreachable_edge_rejected_by_validator(admin_client):
    # No connection seeded, so the A-B edge has no physical path.
    items = [{"name": "Unreachable Lab", "canvas": _canvas_with_names()}]
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        resp = await admin_client.post(
            "/topologies/import",
            params={"format": "json"},
            files={"file": ("t.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
        )
    report = resp.json()
    assert report["rejected"] == 1
    assert "validation failed" in report["rows"][0]["reason"]
    listing = (await admin_client.get("/topologies")).json()["items"]
    assert all(t["name"] != "Unreachable Lab" for t in listing)


@pytest.mark.asyncio
async def test_one_bad_topology_does_not_abort_batch(admin_client):
    await _seed_connection()
    good = {"name": "Good Lab", "canvas": _canvas_with_names()}
    bad = {"name": "Bad Lab", "canvas": _canvas_with_names()}  # uses same names
    items = [good, bad]
    # Resolve only switch-a so the second still fails on the same names? Both use
    # the same names; instead make the bad one structurally invalid by referencing
    # an extra unresolved device.
    bad["canvas"]["nodes"].append(
        {"id": "n3", "data": {"device": {"name": "ghost"}, "label": "ghost"}}
    )
    bad["canvas"]["edges"].append({"id": "e2", "source": "n1", "target": "n3", "data": {}})
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        resp = await admin_client.post(
            "/topologies/import",
            params={"format": "json"},
            files={"file": ("t.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
        )
    report = resp.json()
    assert report["created"] == 1
    assert report["rejected"] == 1
    listing = (await admin_client.get("/topologies")).json()["items"]
    assert any(t["name"] == "Good Lab" for t in listing)
    assert all(t["name"] != "Bad Lab" for t in listing)


@pytest.mark.asyncio
async def test_missing_name_rejected(admin_client):
    items = [{"canvas": {"nodes": [], "edges": []}}]
    with _resolver({}):
        resp = await admin_client.post(
            "/topologies/import",
            params={"format": "json"},
            files={"file": ("t.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
        )
    report = resp.json()
    assert report["rejected"] == 1
    assert "name" in report["rows"][0]["reason"]


@pytest.mark.asyncio
async def test_export_then_import_full_roundtrip(admin_client):
    await _seed_connection()
    canvas = {
        "nodes": [
            {"id": "n1", "data": {"device": {"id": DEV_A, "name": "switch-a"}}},
            {"id": "n2", "data": {"device": {"id": DEV_B, "name": "switch-b"}}},
        ],
        "edges": [{"id": "e1", "source": "n1", "target": "n2", "data": {"layer": "L1"}}],
    }
    create = await admin_client.post("/topologies", json={"name": "Origin"})
    tid = create.json()["id"]
    await admin_client.put(f"/topologies/{tid}", json={"canvas_data": canvas})
    exported = (await admin_client.get("/topologies/export", params={"format": "json"})).text

    # Re-import into the same instance under the exported wire format. The
    # topology already exists by name, so this updates in place, not duplicates.
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        resp = await admin_client.post(
            "/topologies/import",
            params={"format": "json"},
            files={"file": ("t.json", io.BytesIO(exported.encode()), "application/json")},
        )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["updated"] == 1
    assert report["created"] == 0
    listing = (await admin_client.get("/topologies")).json()["items"]
    assert len([t for t in listing if t["name"] == "Origin"]) == 1


# Update-by-name (issue #336) ------------------------------------------------


def _isolated_nodes_canvas():
    """A valid canvas with the two devices as isolated nodes (no edges)."""
    return {
        "nodes": [
            {"id": "n1", "data": {"device": {"name": "switch-a"}, "label": "switch-a"}},
            {"id": "n2", "data": {"device": {"name": "switch-b"}, "label": "switch-b"}},
        ],
        "edges": [],
    }


@pytest.mark.asyncio
async def test_reimport_changed_canvas_updates_in_place(admin_client):
    await _seed_connection()
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        first = await _import_json(admin_client, [{"name": "RT", "canvas": _canvas_with_names()}])
        assert first.json()["created"] == 1
        # Re-import the same name with a different (still valid) canvas.
        second = await _import_json(
            admin_client, [{"name": "RT", "canvas": _isolated_nodes_canvas()}]
        )
    report = second.json()
    assert report["updated"] == 1
    assert report["created"] == 0

    listing = (await admin_client.get("/topologies")).json()["items"]
    matches = [t for t in listing if t["name"] == "RT"]
    assert len(matches) == 1, "update-by-name must not create a duplicate"
    detail = (await admin_client.get(f"/topologies/{matches[0]['id']}")).json()
    assert detail["canvas_data"]["edges"] == [], "canvas should be updated to the new import"
    # Create wrote version 1; the changed re-import appended version 2.
    assert await _count_versions() == 2


@pytest.mark.asyncio
async def test_reimport_identical_is_noop_update(admin_client):
    await _seed_connection()
    items = [{"name": "RT", "canvas": _canvas_with_names()}]
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        await _import_json(admin_client, items)
        second = await _import_json(admin_client, items)
    report = second.json()
    assert report["updated"] == 1
    assert report["created"] == 0
    listing = (await admin_client.get("/topologies")).json()["items"]
    assert len([t for t in listing if t["name"] == "RT"]) == 1
    # A byte-identical re-import is a no-op: no new version row is appended.
    assert await _count_versions() == 1


def _canvas_with_names_as_loaded():
    """`_canvas_with_names` with everything the editor derives on load changed
    (issue #1658): a device status and type from inventory, a label, a line's path
    status, view state, the layer tool, and a viewport. Nothing a user edits."""
    canvas = _canvas_with_names()
    first = canvas["nodes"][0]
    first["type"] = "deviceNode"
    first["measured"] = {"width": 120, "height": 60}
    first["data"]["device"]["status"] = "RESERVED"
    first["data"]["label"] = "switch-a (renamed label)"
    first["data"]["topologyType"] = "PHYSICAL"
    canvas["edges"][0]["data"].update(pathValid=False, pathHopCount=2)
    canvas["selectedEdgeLayer"] = "L3"
    canvas["viewport"] = {"x": 0, "y": 0, "zoom": 1}
    return canvas


@pytest.mark.asyncio
async def test_reimport_differing_only_in_load_derived_fields_skips_version_and_lock(user_client):
    """TOPO-BULK-16, issue #1658: a non-admin re-import whose canvas differs from
    the stored one only in load-derived fields is an `update` with no version, no
    lock lookup (even while another user's live reservation holds the topology),
    and no write: an import file's display fields are as old as its export."""
    await _seed_connection()
    loaded = _canvas_with_names_as_loaded()
    other = {"id": str(uuid.uuid4()), "status": "ACTIVE", "user_id": str(uuid.uuid4())}
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        await _import_json(user_client, [{"name": "RT", "canvas": _canvas_with_names()}])
        listing = (await user_client.get("/topologies")).json()["items"]
        tid = next(t["id"] for t in listing if t["name"] == "RT")
        before = (await user_client.get(f"/topologies/{tid}")).json()
        with _blocking([other]) as lookup:
            resp = await _import_json(user_client, [{"name": "RT", "canvas": loaded}])
            lookup.assert_not_called()
    report = resp.json()
    assert (report["updated"], report["rejected"], report["created"]) == (1, 0, 0)
    assert report["rows"][0]["action"] == "update"
    assert await _count_versions() == 1
    after = (await user_client.get(f"/topologies/{tid}")).json()
    assert after["canvas_data"] == before["canvas_data"]
    assert after["canvas_data"]["nodes"][0]["data"]["device"] == {"name": "switch-a", "id": DEV_A}


@pytest.mark.asyncio
async def test_admin_reimport_differing_only_in_load_derived_fields_writes_nothing(admin_client):
    """The same re-import by an admin (who skips the lock anyway) writes nothing:
    the stored canvas is the first import's and `modified_by` is still unset, as
    the creating import left it (a write would set it to the importer)."""
    await _seed_connection()
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        await _import_json(admin_client, [{"name": "RT", "canvas": _canvas_with_names()}])
        listing = (await admin_client.get("/topologies")).json()["items"]
        tid = next(t["id"] for t in listing if t["name"] == "RT")
        before = (await admin_client.get(f"/topologies/{tid}")).json()
        assert before["modified_by"] is None
        resp = await _import_json(
            admin_client, [{"name": "RT", "canvas": _canvas_with_names_as_loaded()}]
        )
    assert resp.json()["updated"] == 1
    after = (await admin_client.get(f"/topologies/{tid}")).json()
    assert after["canvas_data"] == before["canvas_data"]
    assert after["modified_by"] is None
    assert await _count_versions() == 1


@pytest.mark.asyncio
async def test_reimport_with_a_real_change_beside_load_derived_fields_is_still_locked(
    user_client,
):
    """The same re-import with one line removed rewires the topology, so the lock
    is consulted and another user's live reservation rejects it (TOPO-BULK-17)."""
    await _seed_connection()
    loaded = _canvas_with_names_as_loaded()
    loaded["edges"] = []
    other = {"id": str(uuid.uuid4()), "status": "ACTIVE", "user_id": str(uuid.uuid4())}
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        await _import_json(user_client, [{"name": "RT", "canvas": _canvas_with_names()}])
        with _blocking([other]) as lookup:
            resp = await _import_json(user_client, [{"name": "RT", "canvas": loaded}])
            lookup.assert_awaited_once()
    report = resp.json()
    assert (report["updated"], report["rejected"]) == (0, 1)
    assert await _count_versions() == 1


@pytest.mark.asyncio
async def test_reimport_with_a_real_change_beside_load_derived_fields_appends_a_version(
    admin_client,
):
    await _seed_connection()
    loaded = _canvas_with_names_as_loaded()
    loaded["nodes"][1]["position"] = {"x": 5, "y": 5}
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        await _import_json(admin_client, [{"name": "RT", "canvas": _canvas_with_names()}])
        resp = await _import_json(admin_client, [{"name": "RT", "canvas": loaded}])
    assert resp.json()["updated"] == 1
    assert await _count_versions() == 2


@pytest.mark.asyncio
async def test_dry_run_update_writes_nothing(admin_client):
    await _seed_connection()
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        await _import_json(admin_client, [{"name": "RT", "canvas": _canvas_with_names()}])
        resp = await _import_json(
            admin_client, [{"name": "RT", "canvas": _isolated_nodes_canvas()}], dry_run="true"
        )
    report = resp.json()
    assert report["dry_run"] is True
    assert report["updated"] == 1
    # No write: the stored canvas still has its original edge and only version 1.
    listing = (await admin_client.get("/topologies")).json()["items"]
    tid = next(t["id"] for t in listing if t["name"] == "RT")
    detail = (await admin_client.get(f"/topologies/{tid}")).json()
    assert detail["canvas_data"]["edges"], "dry-run update must not rewrite the canvas"
    assert await _count_versions() == 1


# Dry run is a full rehearsal (issue #1064) ----------------------------------


def _without_flag(report: dict) -> dict:
    return {k: v for k, v in report.items() if k != "dry_run"}


async def _topology_state() -> list[tuple]:
    """Every stored topology and version, for a writes-nothing comparison."""
    async with TestSessionLocal() as session:
        topologies = (await session.execute(select(Topology))).scalars().all()
        versions = (await session.execute(select(TopologyVersion))).scalars().all()
        return sorted(
            [
                ("t", str(t.id), t.name, json.dumps(t.canvas_data, sort_keys=True))
                for t in topologies
            ]
            + [
                ("v", str(v.topology_id), str(v.version_number), v.description or "")
                for v in versions
            ]
        )


@pytest.mark.asyncio
async def test_dry_run_sees_an_earlier_rows_create_as_the_commit_does(admin_client):
    """A file whose second row is judged by what its first one creates: `Once` is
    created, and `Once ` then differs only by a space from a stored name (issue
    #2382). The dry run must reject it too, not report `create, create`. The file also
    carries an update of an existing topology and an unresolvable row, and the dry run
    writes nothing at all."""
    await _seed_connection()
    ghost = _canvas_with_names()
    ghost["nodes"].append({"id": "n3", "data": {"device": {"name": "ghost"}, "label": "ghost"}})
    items = [
        {"name": "Once", "canvas": _canvas_with_names()},
        {"name": "Once ", "canvas": _isolated_nodes_canvas()},
        {"name": "Existing", "canvas": _isolated_nodes_canvas()},
        {"name": "Ghost", "canvas": ghost},
    ]
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        await _import_json(admin_client, [{"name": "Existing", "canvas": _canvas_with_names()}])
        before = await _topology_state()
        dry = (await _import_json(admin_client, items, dry_run="true")).json()
        assert await _topology_state() == before
        real = (await _import_json(admin_client, items)).json()

    assert dry["dry_run"] is True
    assert real["dry_run"] is False
    assert [r["action"] for r in dry["rows"]] == ["create", "reject", "update", "reject"]
    assert dry["rows"][1]["reason"].startswith("no topology is named 'Once ', but one is")
    assert dry["rows"][3]["reason"] == "unresolved device names: ghost"
    assert _without_flag(dry) == _without_flag(real)
    assert await _topology_names(admin_client) == ["Existing", "Once"]


@pytest.mark.asyncio
async def test_dry_run_csv_matches_commit_row_for_row(admin_client):
    """CSV groups rows by topology name, so a name cannot repeat as two
    records; the report for a mixed CSV file (a create, an update of an
    existing topology, an unresolvable device) still matches the commit row
    for row, and the dry run writes nothing."""
    await _seed_connection()
    csv_body = (
        "topology_name,source_device,source_port,target_device,target_port,layer\n"
        "Fresh CSV,switch-a,eth0,switch-b,eth0,L1\n"
        "Existing,switch-b,eth0,switch-a,eth0,L1\n"
        "Ghost CSV,switch-a,eth0,ghost,eth0,L1\n"
    )

    async def _post(dry_run: str) -> dict:
        resp = await admin_client.post(
            "/topologies/import",
            params={"format": "csv", "dry_run": dry_run},
            files={"file": ("t.csv", io.BytesIO(csv_body.encode()), "text/csv")},
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        await _import_json(admin_client, [{"name": "Existing", "canvas": _canvas_with_names()}])
        before = await _topology_state()
        dry = await _post("true")
        assert await _topology_state() == before
        real = await _post("false")

    assert [r["action"] for r in dry["rows"]] == ["create", "update", "reject"]
    assert _without_flag(dry) == _without_flag(real)


@pytest.mark.asyncio
async def test_mixed_create_and_update_batch(admin_client):
    await _seed_connection()
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        await _import_json(admin_client, [{"name": "Existing", "canvas": _canvas_with_names()}])
        resp = await _import_json(
            admin_client,
            [
                {"name": "Existing", "canvas": _isolated_nodes_canvas()},
                {"name": "BrandNew", "canvas": _canvas_with_names()},
            ],
        )
    report = resp.json()
    assert report["total"] == 2
    assert report["created"] == 1
    assert report["updated"] == 1
    assert report["rejected"] == 0
    actions = {r["identity"]: r["action"] for r in report["rows"]}
    assert actions == {"Existing": "update", "BrandNew": "create"}


@pytest.mark.asyncio
async def test_update_blocked_by_other_users_active_reservation(user_client):
    await _seed_connection()
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        await _import_json(user_client, [{"name": "Locked", "canvas": _canvas_with_names()}])
        other = {"id": str(uuid.uuid4()), "status": "ACTIVE", "user_id": str(uuid.uuid4())}
        with _blocking([other]):
            resp = await _import_json(
                user_client, [{"name": "Locked", "canvas": _isolated_nodes_canvas()}]
            )
    report = resp.json()
    assert report["rejected"] == 1
    assert report["updated"] == 0
    row = report["rows"][0]
    assert row["identity"] == "Locked"
    assert row["reason"] == (
        "topology is in use by an active reservation owned by another user; "
        "bulk import cannot rewire it"
    )
    # The rewrite was refused: the stored canvas still has its original edge.
    listing = (await user_client.get("/topologies")).json()["items"]
    tid = next(t["id"] for t in listing if t["name"] == "Locked")
    detail = (await user_client.get(f"/topologies/{tid}")).json()
    assert detail["canvas_data"]["edges"], "locked topology wiring must be untouched"


@pytest.mark.asyncio
async def test_update_allowed_when_reservation_is_own(user_client):
    await _seed_connection()
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        await _import_json(user_client, [{"name": "Mine", "canvas": _canvas_with_names()}])
        own = {"id": str(uuid.uuid4()), "status": "ACTIVE", "user_id": USER_ID}
        with _blocking([own]):
            resp = await _import_json(
                user_client, [{"name": "Mine", "canvas": _isolated_nodes_canvas()}]
            )
    report = resp.json()
    assert report["updated"] == 1
    assert report["rejected"] == 0


@pytest.mark.asyncio
async def test_admin_bypasses_reservation_lock(admin_client):
    await _seed_connection()
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        await _import_json(admin_client, [{"name": "AdminLock", "canvas": _canvas_with_names()}])
        other = {"id": str(uuid.uuid4()), "status": "ACTIVE", "user_id": str(uuid.uuid4())}
        with _blocking([other]):
            resp = await _import_json(
                admin_client, [{"name": "AdminLock", "canvas": _isolated_nodes_canvas()}]
            )
    report = resp.json()
    assert report["updated"] == 1
    assert report["rejected"] == 0


# Creator-or-admin gate on the update path (issue #464) -----------------------


def _canvas_with_ids():
    """The stored form of _canvas_with_names(): device ids already resolved."""
    return {
        "nodes": [
            {
                "id": "n1",
                "data": {"device": {"id": DEV_A, "name": "switch-a"}, "label": "switch-a"},
            },
            {
                "id": "n2",
                "data": {"device": {"id": DEV_B, "name": "switch-b"}, "label": "switch-b"},
            },
        ],
        "edges": [
            {"id": "e1", "source": "n1", "target": "n2", "data": {"layer": "L1"}},
        ],
    }


async def _seed_topology(name, created_by, canvas, created_at=None):
    """Seed a topology row directly so created_by can be an arbitrary user."""
    async with TestSessionLocal() as session:
        topology = Topology(
            name=name,
            created_by=uuid.UUID(created_by),
            owner_name="seeded",
            canvas_data=canvas,
        )
        if created_at is not None:
            topology.created_at = created_at
        session.add(topology)
        await session.commit()
        return str(topology.id)


async def _stored_canvas(topology_id):
    async with TestSessionLocal() as session:
        topology = await session.get(Topology, uuid.UUID(topology_id))
        return topology.canvas_data


@pytest.mark.asyncio
async def test_cross_owner_update_rejected_for_nonadmin(user_client):
    """A non-admin importing a name owned by another user is rejected per row
    with the pinned not_authorized reason; the victim canvas is untouched."""
    await _seed_connection()
    seeded = _canvas_with_ids()
    tid = await _seed_topology("Theirs", OTHER_ID, seeded)
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        resp = await _import_json(
            user_client, [{"name": "Theirs", "canvas": _isolated_nodes_canvas()}]
        )
    report = resp.json()
    assert report["rejected"] == 1
    assert report["updated"] == 0
    assert report["created"] == 0
    row = report["rows"][0]
    assert row["action"] == "reject"
    assert row["identity"] == "Theirs"
    assert row["reason"] == NOT_OWNED_REASON
    # The overwrite was refused: stored canvas is byte-identical to the seed
    # and no version row was appended.
    assert await _stored_canvas(tid) == seeded
    assert await _count_versions() == 0


@pytest.mark.asyncio
async def test_self_update_succeeds_for_nonadmin(user_client):
    """A non-admin updating their own topology by import still succeeds."""
    await _seed_connection()
    tid = await _seed_topology("Mine464", USER_ID, _canvas_with_ids())
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}), _blocking([]):
        resp = await _import_json(
            user_client, [{"name": "Mine464", "canvas": _isolated_nodes_canvas()}]
        )
    report = resp.json()
    assert report["updated"] == 1
    assert report["rejected"] == 0
    assert (await _stored_canvas(tid))["edges"] == []


@pytest.mark.asyncio
async def test_cross_owner_update_succeeds_for_admin(admin_client):
    """An admin may update another user's topology by import (matching PUT)."""
    await _seed_connection()
    tid = await _seed_topology("TheirsAdmin", OTHER_ID, _canvas_with_ids())
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        resp = await _import_json(
            admin_client, [{"name": "TheirsAdmin", "canvas": _isolated_nodes_canvas()}]
        )
    report = resp.json()
    assert report["updated"] == 1
    assert report["rejected"] == 0
    assert (await _stored_canvas(tid))["edges"] == []
    assert await _count_versions() == 1


@pytest.mark.asyncio
async def test_dry_run_reports_cross_owner_rejection_identically(user_client):
    """dry_run surfaces the same pinned rejection as a committing import."""
    await _seed_connection()
    seeded = _canvas_with_ids()
    tid = await _seed_topology("TheirsDry", OTHER_ID, seeded)
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        resp = await _import_json(
            user_client,
            [{"name": "TheirsDry", "canvas": _isolated_nodes_canvas()}],
            dry_run="true",
        )
    report = resp.json()
    assert report["dry_run"] is True
    assert report["rejected"] == 1
    assert report["updated"] == 0
    assert report["rows"][0]["reason"] == NOT_OWNED_REASON
    assert await _stored_canvas(tid) == seeded
    assert await _count_versions() == 0


@pytest.mark.asyncio
async def test_owned_match_preferred_over_older_foreign_topology(user_client):
    """When names collide, the actor's own topology is the update target even
    when another user's same-named topology is older; the foreign row is
    untouched and nothing is rejected (the accidental-clobber half of #464)."""
    await _seed_connection()
    foreign_canvas = _canvas_with_ids()
    foreign_tid = await _seed_topology(
        "Shared", OTHER_ID, foreign_canvas, created_at=datetime(2020, 1, 1)
    )
    own_tid = await _seed_topology(
        "Shared", USER_ID, _canvas_with_ids(), created_at=datetime(2024, 1, 1)
    )
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}), _blocking([]):
        resp = await _import_json(
            user_client, [{"name": "Shared", "canvas": _isolated_nodes_canvas()}]
        )
    report = resp.json()
    assert report["updated"] == 1
    assert report["rejected"] == 0
    assert (await _stored_canvas(own_tid))["edges"] == []
    assert await _stored_canvas(foreign_tid) == foreign_canvas


@pytest.mark.asyncio
async def test_an_admins_own_topology_is_not_preferred_over_another_of_its_name(admin_client):
    """An admin may update both, so a row with no id cannot say which it means and
    updates neither (issue #2382)."""
    await _seed_connection()
    foreign_canvas = _canvas_with_ids()
    foreign_tid = await _seed_topology(
        "SharedAdmin", OTHER_ID, foreign_canvas, created_at=datetime(2020, 1, 1)
    )
    own_canvas = _canvas_with_ids()
    own_tid = await _seed_topology(
        "SharedAdmin", ADMIN_ID, own_canvas, created_at=datetime(2024, 1, 1)
    )
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        resp = await _import_json(
            admin_client, [{"name": "SharedAdmin", "canvas": _isolated_nodes_canvas()}]
        )
    report = resp.json()
    assert (report["updated"], report["rejected"]) == (0, 1)
    assert report["rows"][0]["reason"].startswith("more than one topology is named 'SharedAdmin'")
    assert await _stored_canvas(own_tid) == own_canvas
    assert await _stored_canvas(foreign_tid) == foreign_canvas


@pytest.mark.asyncio
async def test_ownership_gate_precedes_reservation_lock(user_client):
    """A cross-owner match rejects on ownership, not the reservation lock,
    mirroring the interactive PUT's check order."""
    await _seed_connection()
    await _seed_topology("TheirsLocked", OTHER_ID, _canvas_with_ids())
    other = {"id": str(uuid.uuid4()), "status": "ACTIVE", "user_id": OTHER_ID}
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}), _blocking([other]):
        resp = await _import_json(
            user_client, [{"name": "TheirsLocked", "canvas": _isolated_nodes_canvas()}]
        )
    report = resp.json()
    assert report["rejected"] == 1
    assert report["rows"][0]["reason"] == NOT_OWNED_REASON


# CSV port columns (issue #1006) ----------------------------------------------


def _editor_canvas():
    """Two edges between the same devices, built the way the wiring dialog builds
    them: chosen ports on ``source_port_name``/``target_port_name`` and React Flow
    handle ids (never port names) on ``sourceHandle``/``targetHandle``."""
    return {
        "nodes": [
            {"id": "n1", "data": {"device": {"id": DEV_A, "name": "switch-a"}}},
            {"id": "n2", "data": {"device": {"id": DEV_B, "name": "switch-b"}}},
        ],
        "edges": [
            {
                "id": "e1",
                "source": "n1",
                "target": "n2",
                "sourceHandle": "right",
                "targetHandle": "left",
                "data": {
                    "layer": "L1",
                    "source_port_name": "eth1",
                    "target_port_name": "eth1",
                },
            },
            {
                "id": "e2",
                "source": "n1",
                "target": "n2",
                "sourceHandle": "bottom",
                "targetHandle": "top",
                "data": {
                    "layer": "L1",
                    "source_port_name": "eth0",
                    "target_port_name": "eth0",
                },
            },
        ],
    }


async def _seed_second_connection():
    async with TestSessionLocal() as session:
        session.add(
            Connection(
                device_a_id=uuid.UUID(DEV_A),
                port_a="eth1",
                device_b_id=uuid.UUID(DEV_B),
                port_b="eth1",
                created_by="seed",
            )
        )
        await session.commit()


@pytest.mark.asyncio
async def test_export_csv_writes_editor_port_names_not_handles(admin_client):
    create = await admin_client.post("/topologies", json={"name": "Editor Lab"})
    await admin_client.put(
        f"/topologies/{create.json()['id']}", json={"canvas_data": _editor_canvas()}
    )
    resp = await admin_client.get("/topologies/export", params={"format": "csv"})
    rows = list(csv.DictReader(io.StringIO(resp.text)))
    assert [(r["source_port"], r["target_port"]) for r in rows] == [
        ("eth1", "eth1"),
        ("eth0", "eth0"),
    ]
    assert not any(
        cell in ("right", "left", "top", "bottom")
        for r in rows
        for cell in (r["source_port"], r["target_port"])
    )


@pytest.mark.asyncio
async def test_export_csv_port_precedence_and_empty_cells(admin_client):
    """``*_port_name`` wins over the legacy ``sourcePort``; an edge with no chosen
    port exports an empty cell even when it carries a handle id."""
    canvas = {
        "nodes": _editor_canvas()["nodes"],
        "edges": [
            {
                "id": "e1",
                "source": "n1",
                "target": "n2",
                "data": {
                    "source_port_name": "eth1",
                    "sourcePort": "legacy-src",
                    "targetPort": "legacy-tgt",
                },
            },
            {
                "id": "e2",
                "source": "n1",
                "target": "n2",
                "sourceHandle": "right",
                "targetHandle": "left",
                "data": {"layer": "L1"},
            },
        ],
    }
    create = await admin_client.post("/topologies", json={"name": "Precedence Lab"})
    await admin_client.put(f"/topologies/{create.json()['id']}", json={"canvas_data": canvas})
    resp = await admin_client.get("/topologies/export", params={"format": "csv"})
    rows = list(csv.DictReader(io.StringIO(resp.text)))
    assert [(r["source_port"], r["target_port"]) for r in rows] == [
        ("eth1", "legacy-tgt"),
        ("", ""),
    ]


@pytest.mark.asyncio
async def test_csv_export_import_preserves_ports_through_fork_resolve(admin_client):
    """Export then import then fork resolve yields the same wires (issue #1006)."""
    from app.services.fork_save_service import resolve_canvas_wiring

    await _seed_connection()
    await _seed_second_connection()
    create = await admin_client.post("/topologies", json={"name": "Port Lab"})
    tid = create.json()["id"]
    await admin_client.put(f"/topologies/{tid}", json={"canvas_data": _editor_canvas()})

    async with TestSessionLocal() as session:
        before = await resolve_canvas_wiring(session, _editor_canvas())
    before_wires = sorted((s.port_a, s.port_b) for s in before.specs)
    assert before_wires == [("eth0", "eth0"), ("eth1", "eth1")]

    exported = (await admin_client.get("/topologies/export", params={"format": "csv"})).content
    # Without its id, and with the source renamed, the row creates a fresh topology from
    # the CSV alone.
    csv_body = _without_ids(exported, "csv")
    await admin_client.put(f"/topologies/{tid}", json={"name": "Port Lab source"})
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        imported = await admin_client.post(
            "/topologies/import",
            params={"format": "csv"},
            files={"file": ("t.csv", io.BytesIO(csv_body), "text/csv")},
        )
    assert imported.status_code == 200, imported.text
    assert imported.json()["created"] == 1, imported.text

    listing = (await admin_client.get("/topologies")).json()["items"]
    new_id = next(t["id"] for t in listing if t["name"] == "Port Lab")
    canvas = (await admin_client.get(f"/topologies/{new_id}")).json()["canvas_data"]
    ports = [
        (e["data"].get("source_port_name"), e["data"].get("target_port_name"))
        for e in canvas["edges"]
    ]
    assert ports == [("eth1", "eth1"), ("eth0", "eth0")]
    assert all("sourcePort" not in e["data"] for e in canvas["edges"])

    async with TestSessionLocal() as session:
        after = await resolve_canvas_wiring(session, canvas)
    assert sorted((s.port_a, s.port_b) for s in after.specs) == before_wires


def test_parse_csv_empty_port_cell_leaves_side_unconstrained():
    from app.services.bulk_service import parse_csv_topologies

    body = (
        "topology_name,source_device,source_port,target_device,target_port,layer\n"
        "Lab,switch-a,'=eth0,switch-b,,L1\n"
    )
    [record] = parse_csv_topologies(body.encode())
    data = record["canvas"]["edges"][0]["data"]
    # The neutralizing quote comes back off (issue #910) and the empty cell is absent.
    assert data == {"layer": "L1", "source_port_name": "=eth0"}


# A lone surrogate in an imported JSON file ----------------------------------------
#
# The file is a multipart upload, which the shared body check passes through, and its
# JSON is parsed here: `json.loads` turns an escape such as \ud800 into a lone
# surrogate, which no response, database write, or later read can encode.

_SUR = chr(0xD800)  # built, so no source escape is decoded early


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "items",
    [
        [{"name": "lab" + _SUR, "canvas": {"nodes": [], "edges": []}}],
        [{"name": "lab", "canvas": {"nodes": [{"id": "n", "data": {"label": _SUR}}], "edges": []}}],
        {"items": [{"name": "lab", "canvas": {"nodes": [], "edges": []}}], "x" + _SUR: 1},
    ],
    ids=["name", "nested_canvas_value", "key"],
)
async def test_a_json_import_holding_a_lone_surrogate_is_a_fixed_422(admin_client, items):
    before = await _count_versions()
    resp = await admin_client.post(
        "/topologies/import",
        params={"format": "json"},
        files={"file": ("t.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": IMPORT_NOT_TEXT_DETAIL}
    assert IMPORT_NOT_TEXT_DETAIL == (
        "Import file holds a lone surrogate escape, which is not valid text; fix it and retry"
    )
    assert await _count_versions() == before


@pytest.mark.asyncio
async def test_a_json_import_with_a_surrogate_pair_escape_is_not_refused(admin_client):
    """A character outside the BMP written as two escapes is one code point once parsed."""
    items = [{"name": "lab \U0001f511", "canvas": {"nodes": [], "edges": []}}]
    resp = await admin_client.post(
        "/topologies/import",
        params={"format": "json"},
        files={"file": ("t.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["created"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fmt", "body"),
    [
        ("csv", "topology_name,source_device\ncaf\xe9,a\n".encode("latin-1")),
        ("json", '[{"name": "caf\xe9"}]'.encode("latin-1")),
        ("json", '[{"name": "x\ud800"}]'.encode("utf-8", "surrogatepass")),
    ],
    ids=["latin1_csv", "latin1_json", "raw_surrogate_bytes"],
)
async def test_a_non_utf8_import_file_is_422_naming_the_encoding(admin_client, fmt, body):
    """A file that is not UTF-8 raised UnicodeDecodeError, a 500, as it did on inventory
    before issue #1022. It is a client input error: a 422 naming the encoding."""
    before = await _count_versions()
    resp = await admin_client.post(
        "/topologies/import",
        params={"format": fmt},
        files={"file": (f"t.{fmt}", io.BytesIO(body), "text/plain")},
    )
    assert resp.status_code == 422, resp.text
    assert resp.json() == {
        "detail": "Import file must be UTF-8 encoded; re-save it as UTF-8 and retry"
    }
    assert await _count_versions() == before


@pytest.mark.asyncio
async def test_a_topology_upload_over_the_bound_is_a_413(admin_client, monkeypatch):
    """Issue #1417: `await file.read()` held the whole upload in memory before
    it was parsed, on the event loop every topology read depends on."""
    from unittest.mock import patch

    from app.routes import bulk as bulk_router

    monkeypatch.setattr(bulk_router, "IMPORT_UPLOAD_BYTES", 16)
    body = json.dumps([{"name": "topology-one"}]).encode()
    assert len(body) > 16

    with patch("app.routes.bulk.import_topologies", side_effect=AssertionError("parsed")) as parse:
        resp = await admin_client.post(
            "/topologies/import",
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
async def test_the_bound_is_exact_one_byte_over_is_refused(admin_client, monkeypatch):
    """The cap is a byte count: at it is accepted, one byte over is refused.

    Mutation-checked: changing `len(raw) > limit` to `>=` makes this fail, and
    inventory already had the same test.
    """
    from app.routes import bulk as bulk_router

    body = b'[{"name": "topology-one"}]'

    monkeypatch.setattr(bulk_router, "IMPORT_UPLOAD_BYTES", len(body))
    at_bound = await admin_client.post(
        "/topologies/import",
        params={"format": "json"},
        files={"file": ("at.json", io.BytesIO(body), "application/json")},
    )
    assert at_bound.status_code == 200, at_bound.text

    monkeypatch.setattr(bulk_router, "IMPORT_UPLOAD_BYTES", len(body) - 1)
    over = await admin_client.post(
        "/topologies/import",
        params={"format": "json"},
        files={"file": ("over.json", io.BytesIO(body), "application/json")},
    )
    assert over.status_code == 413
    assert over.json()["detail"][0]["msg"] == (f"Request body is larger than {len(body) - 1} bytes")


@pytest.mark.asyncio
async def test_the_read_asks_for_exactly_one_byte_past_the_bound(monkeypatch):
    """Mutation-checked: `file.read()` with the length check kept fails this."""
    from app.routes import bulk as bulk_router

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
# than `sys.get_int_max_str_digits()`, 4,300 digits by default; both were 500s, which
# any signed-in user could reach with a 20 KB file. The depth bound is the
# interpreter's, not HERD's: on 3.12 and 3.13 it is the C recursion limit, on 3.14 a
# C stack budget, and `sys.setrecursionlimit` moves neither. Measured from a script's
# top level, bare `json.loads` refused at about 10,000 levels on 3.12 and 3.13 and at
# about 43,000 to 52,000 on the 3.14 builds tried; each figure moves a few levels, or a
# few dozen on 3.14, with the depth of the call stack it runs on. So no test pins a
# depth: `_parser_depth_bound` measures where `json.loads` first refuses on the running
# interpreter, and the boundary cases sit `_DEPTH_MARGIN` levels either side of it,
# which covers the difference between the measuring call stack and the route's.
# `_DEEP` is past every bound measured (3.12 to 3.14) and, as arrays, 200,000 bytes.

_UNREADABLE = "Invalid JSON: the document is nested too deeply or holds a number too long to read"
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
    assert sys.get_int_max_str_digits() == 4300
    # Past the bound on this interpreter, so _DEEP is a refusal, not a parse.
    assert _parser_depth_bound() + _DEPTH_MARGIN < _DEEP


# Whole documents the parser refuses; each answers the one fixed detail.
_UNREADABLE_DOCS = {
    "deep_arrays": lambda bound: _nest(_DEEP),
    "deep_just_over_the_bound": lambda bound: _nest(bound + _DEPTH_MARGIN),
    "deep_objects": lambda bound: '{"a": ' * _DEEP + "1" + "}" * _DEEP,
    "deep_beside_items": lambda bound: '{"items": [], "x": ' + _nest(_DEEP) + "}",
    "long_int": lambda bound: _DIGITS_OVER_LIMIT,
    "negative_long_int": lambda bound: "-" + _DIGITS_OVER_LIMIT,
    "long_int_nested_in_a_canvas": lambda bound: (
        '[{"name": "lab", "canvas": {"nodes": [{"id": "n", "data": {"x": -'
        + _DIGITS_OVER_LIMIT
        + '}}], "edges": []}}]'
    ),
    "long_int_then_deep": lambda bound: "[" + _DIGITS_OVER_LIMIT + ", " + _nest(_DEEP) + "]",
    "deep_then_long_int": lambda bound: "[" + _nest(_DEEP, _DIGITS_OVER_LIMIT) + ", 1]",
}


@pytest.mark.parametrize("kind", list(_UNREADABLE_DOCS))
def test_parse_json_topologies_refuses_an_unreadable_document_with_the_fixed_detail(kind):
    doc = _UNREADABLE_DOCS[kind](_parser_depth_bound())
    with pytest.raises(HTTPException) as exc:
        parse_json_topologies(doc.encode())
    assert exc.value.status_code == 422
    assert exc.value.detail == _UNREADABLE


def test_parse_json_topologies_reads_a_document_just_under_the_depth_bound():
    depth = _parser_depth_bound() - _DEPTH_MARGIN
    items = parse_json_topologies(_nest(depth).encode())
    # Never compare the nested value itself: the comparison recurses as deep.
    assert isinstance(items, list)
    assert len(items) == 1


@pytest.mark.parametrize("sign", ["", "-"])
def test_parse_json_topologies_reads_an_integer_at_the_digit_limit(sign):
    items = parse_json_topologies(f"[{sign}{_DIGITS_AT_LIMIT}]".encode())
    assert items == [int(sign + _DIGITS_AT_LIMIT)]


def test_parse_json_topologies_keeps_the_decoder_position_for_a_syntax_error():
    with pytest.raises(HTTPException) as exc:
        parse_json_topologies(b"[")
    assert exc.value.status_code == 422
    assert exc.value.detail == "Invalid JSON: Expecting value: line 1 column 2 (char 1)"


# Fragments the parser refuses, placed beside the items or inside the valid topology.
_UNREADABLE_FRAGMENTS = {
    "deep": lambda bound: _nest(_DEEP),
    "deep_just_over_the_bound": lambda bound: _nest(bound + _DEPTH_MARGIN),
    "long_int": lambda bound: _DIGITS_OVER_LIMIT,
    "negative_long_int": lambda bound: '[0, {"b": -' + _DIGITS_OVER_LIMIT + "}]",
    "long_int_then_deep": lambda bound: "[" + _DIGITS_OVER_LIMIT + ", " + _nest(_DEEP) + "]",
    "deep_then_long_int": lambda bound: _nest(_DEEP, _DIGITS_OVER_LIMIT),
}

_VALID_TOPOLOGY = {"name": "lab", "canvas": {"nodes": [], "edges": []}}


def _with_fragment(fragment: str, placement: str) -> bytes:
    row_json = json.dumps(_VALID_TOPOLOGY)
    if placement == "beside_items":
        return ('{"items": [' + row_json + '], "x": ' + fragment + "}").encode()
    return ('{"items": [' + row_json[:-1] + ', "extra": ' + fragment + "}]}").encode()


async def _topology_names(client) -> list[str]:
    return sorted(t["name"] for t in (await client.get("/topologies")).json()["items"])


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("fragment", list(_UNREADABLE_FRAGMENTS))
@pytest.mark.parametrize("placement", ["beside_items", "inside_a_row"])
async def test_an_unreadable_json_import_is_a_fixed_422_and_writes_nothing(
    user_client, dry_run, fragment, placement
):
    """Issue #1511: each of these answered 500 through the route, to a non-admin."""
    before = await _count_versions()
    body = _with_fragment(_UNREADABLE_FRAGMENTS[fragment](_parser_depth_bound()), placement)
    resp = await user_client.post(
        "/topologies/import",
        params={"format": "json", "dry_run": dry_run},
        files={"file": ("t.json", io.BytesIO(body), "application/json")},
    )
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": _UNREADABLE}
    assert await _count_versions() == before
    assert await _topology_names(user_client) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fragment",
    [
        lambda bound: _nest(bound - _DEPTH_MARGIN),
        lambda bound: "[" + _DIGITS_AT_LIMIT + ", -" + _DIGITS_AT_LIMIT + "]",
    ],
    ids=["deep_just_under_the_bound", "ints_at_the_digit_limit"],
)
async def test_a_json_import_just_under_the_parser_bounds_imports(user_client, fragment):
    """The other side of each boundary: the same file shape parses and its topology lands."""
    body = _with_fragment(fragment(_parser_depth_bound()), "beside_items")
    resp = await user_client.post(
        "/topologies/import",
        params={"format": "json"},
        files={"file": ("t.json", io.BytesIO(body), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["created"] == 1, resp.text
    assert await _topology_names(user_client) == ["lab"]


# A JSON import item the importer cannot read (issue #1573) --------------------------
#
# An item that is not an object, a `name` that is not a string, or a canvas whose
# parts the device-name pass reads are the wrong type. The pass over every record's
# device names runs before any row, and the name is read before the row's `try`, so
# most of these answered 500 to any signed-in user (a bad name after the rows before
# it had committed), and the ones that are empty, zero, or false were read as absent;
# TOPO-BULK-21 lists which. Each is now a rejected row with a fixed reason and the
# rest of the batch runs (TOPO-BULK-18, TOPO-BULK-21).

_ROW_NOT_AN_OBJECT = "row is not an object"
_NAME_NOT_A_STRING = "name: must be a string"

_TOPO_NON_OBJECTS = {
    "empty_list": [],
    "list": ["lab"],
    "string": "lab",
    "empty_string": "",
    "int": 1,
    "zero": 0,
    "float": 1.5,
    "true": True,
    "false": False,
    "null": None,
}

_TOPO_NON_STRING_NAMES = {
    "int": 1,
    "zero": 0,
    "float": 1.5,
    "true": True,
    "false": False,
    "empty_list": [],
    "list": ["lab"],
    "empty_object": {},
    "object": {"name": "lab"},
}

_GOOD_TOPOLOGIES = [
    {"name": "lab-a", "canvas": {"nodes": [], "edges": []}},
    {"name": "lab-b", "canvas": {"nodes": [], "edges": []}},
]


def _placed(bad, position: str) -> tuple[list, int]:
    index = {"first": 0, "middle": 1, "last": 2}[position]
    items = list(_GOOD_TOPOLOGIES)
    items.insert(index, bad)
    return items, index


def _rows_with_reject(bad_index: int, reason: str, identity: str | None = None) -> list[dict]:
    names = iter(t["name"] for t in _GOOD_TOPOLOGIES)
    return [
        {"row": i, "action": "reject", "identity": identity, "reason": reason}
        if i == bad_index
        else {"row": i, "action": "create", "identity": next(names), "reason": None}
        for i in range(len(_GOOD_TOPOLOGIES) + 1)
    ]


async def _assert_good_rows_landed(client, dry_run: bool) -> None:
    expected = [] if dry_run else sorted(t["name"] for t in _GOOD_TOPOLOGIES)
    assert await _topology_names(client) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("kind", list(_TOPO_NON_OBJECTS))
@pytest.mark.parametrize("position", ["first", "middle", "last"])
async def test_an_item_that_is_not_an_object_is_a_rejected_row(
    user_client, dry_run, kind, position
):
    items, bad_index = _placed(_TOPO_NON_OBJECTS[kind], position)
    resp = await _import_json(user_client, items, dry_run=str(dry_run).lower())
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["rows"] == _rows_with_reject(bad_index, _ROW_NOT_AN_OBJECT)
    assert (report["total"], report["created"], report["rejected"]) == (3, 2, 1)
    await _assert_good_rows_landed(user_client, dry_run)


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("kind", list(_TOPO_NON_STRING_NAMES))
async def test_an_item_whose_name_is_not_a_string_is_a_rejected_row(user_client, dry_run, kind):
    bad = {"name": _TOPO_NON_STRING_NAMES[kind], "canvas": {"nodes": [], "edges": []}}
    items, bad_index = _placed(bad, "middle")
    resp = await _import_json(user_client, items, dry_run=str(dry_run).lower())
    assert resp.status_code == 200, resp.text
    assert resp.json()["rows"] == _rows_with_reject(bad_index, _NAME_NOT_A_STRING)
    await _assert_good_rows_landed(user_client, dry_run)


def _device_node(name="switch-a", **overrides) -> dict:
    node = {"id": "n1", "data": {"device": {"name": name}, "label": "x"}}
    node.update(overrides)
    return node


# Each canvas a record may carry that the device-name pass could not read, and the
# fixed reason it is rejected with: `<path>: <message>`, the path naming the node by
# its index and never a value from the file.
_BAD_CANVASES = {
    "canvas_int": (1, "canvas: must be an object"),
    "canvas_zero": (0, "canvas: must be an object"),
    "canvas_string": ("x", "canvas: must be an object"),
    "canvas_empty_string": ("", "canvas: must be an object"),
    "canvas_list": ([{"nodes": []}], "canvas: must be an object"),
    "canvas_empty_list": ([], "canvas: must be an object"),
    "canvas_true": (True, "canvas: must be an object"),
    "nodes_string": ({"nodes": "n1"}, "canvas.nodes: must be a list"),
    "nodes_int": ({"nodes": 1}, "canvas.nodes: must be a list"),
    "nodes_object": ({"nodes": {"n1": {}}}, "canvas.nodes: must be a list"),
    "nodes_empty_object": ({"nodes": {}}, "canvas.nodes: must be a list"),
    "nodes_true": ({"nodes": True}, "canvas.nodes: must be a list"),
    "node_int": ({"nodes": [1]}, "canvas.nodes.0: must be an object"),
    "node_null": ({"nodes": [None]}, "canvas.nodes.0: must be an object"),
    "node_string": ({"nodes": ["n1"]}, "canvas.nodes.0: must be an object"),
    "node_list": ({"nodes": [[]]}, "canvas.nodes.0: must be an object"),
    "second_node_int": ({"nodes": [_device_node(), 1]}, "canvas.nodes.1: must be an object"),
    "last_of_three_nodes": (
        {"nodes": [_device_node(), {"id": "n2"}, "n3"]},
        "canvas.nodes.2: must be an object",
    ),
    "data_int": ({"nodes": [{"id": "n1", "data": 1}]}, "canvas.nodes.0.data: must be an object"),
    "data_string": (
        {"nodes": [{"id": "n1", "data": "x"}]},
        "canvas.nodes.0.data: must be an object",
    ),
    "data_list": (
        {"nodes": [{"id": "n1", "data": [{"device": {}}]}]},
        "canvas.nodes.0.data: must be an object",
    ),
    "data_false": (
        {"nodes": [{"id": "n1", "data": False}]},
        "canvas.nodes.0.data: must be an object",
    ),
    "device_int": (
        {"nodes": [{"id": "n1", "data": {"device": 1}}]},
        "canvas.nodes.0.data.device: must be an object",
    ),
    "device_string": (
        {"nodes": [{"id": "n1", "data": {"device": "switch-a"}}]},
        "canvas.nodes.0.data.device: must be an object",
    ),
    "device_list": (
        {"nodes": [{"id": "n1", "data": {"device": ["switch-a"]}}]},
        "canvas.nodes.0.data.device: must be an object",
    ),
    "device_empty_string": (
        {"nodes": [{"id": "n1", "data": {"device": ""}}]},
        "canvas.nodes.0.data.device: must be an object",
    ),
    "device_name_int": (
        {"nodes": [_device_node(name=1)]},
        "canvas.nodes.0.data.device.name: must be a string",
    ),
    "device_name_list": (
        {"nodes": [_device_node(name=["switch-a"])]},
        "canvas.nodes.0.data.device.name: must be a string",
    ),
    "device_name_object": (
        {"nodes": [_device_node(name={"a": "b"})]},
        "canvas.nodes.0.data.device.name: must be a string",
    ),
    "device_name_true": (
        {"nodes": [_device_node(name=True)]},
        "canvas.nodes.0.data.device.name: must be a string",
    ),
    "second_device_name_int": (
        {"nodes": [_device_node(), _device_node(name=2, id="n2")]},
        "canvas.nodes.1.data.device.name: must be a string",
    ),
    # Wrong-typed values that are falsy: each `is None` test must not become a
    # truthiness test, which would read them as absent.
    "canvas_false": (False, "canvas: must be an object"),
    "nodes_zero": ({"nodes": 0}, "canvas.nodes: must be a list"),
    "nodes_false": ({"nodes": False}, "canvas.nodes: must be a list"),
    "nodes_empty_string": ({"nodes": ""}, "canvas.nodes: must be a list"),
    "node_zero": ({"nodes": [0]}, "canvas.nodes.0: must be an object"),
    "node_false": ({"nodes": [False]}, "canvas.nodes.0: must be an object"),
    "node_empty_string": ({"nodes": [""]}, "canvas.nodes.0: must be an object"),
    "data_zero": ({"nodes": [{"data": 0}]}, "canvas.nodes.0.data: must be an object"),
    "data_empty_string": ({"nodes": [{"data": ""}]}, "canvas.nodes.0.data: must be an object"),
    "data_empty_list": ({"nodes": [{"data": []}]}, "canvas.nodes.0.data: must be an object"),
    "device_zero": (
        {"nodes": [{"data": {"device": 0}}]},
        "canvas.nodes.0.data.device: must be an object",
    ),
    "device_false": (
        {"nodes": [{"data": {"device": False}}]},
        "canvas.nodes.0.data.device: must be an object",
    ),
    "device_empty_list": (
        {"nodes": [{"data": {"device": []}}]},
        "canvas.nodes.0.data.device: must be an object",
    ),
    "device_name_zero": (
        {"nodes": [_device_node(name=0)]},
        "canvas.nodes.0.data.device.name: must be a string",
    ),
    "device_name_zero_float": (
        {"nodes": [_device_node(name=0.0)]},
        "canvas.nodes.0.data.device.name: must be a string",
    ),
    "device_name_false": (
        {"nodes": [_device_node(name=False)]},
        "canvas.nodes.0.data.device.name: must be a string",
    ),
    "device_name_empty_list": (
        {"nodes": [_device_node(name=[])]},
        "canvas.nodes.0.data.device.name: must be a string",
    ),
    "device_name_empty_object": (
        {"nodes": [_device_node(name={})]},
        "canvas.nodes.0.data.device.name: must be a string",
    ),
    # A null or absent part early in the canvas, then a bad part in a later node:
    # passing the null part must move on to the next node, never end the check.
    "absent_data_then_bad_node": (
        {"nodes": [{"id": "n1"}, 1]},
        "canvas.nodes.1: must be an object",
    ),
    "null_data_then_bad_node": (
        {"nodes": [{"id": "n1", "data": None}, 1]},
        "canvas.nodes.1: must be an object",
    ),
    "absent_device_then_bad_node": (
        {"nodes": [{"id": "n1", "data": {"label": "x"}}, 1]},
        "canvas.nodes.1: must be an object",
    ),
    "null_device_then_bad_node": (
        {"nodes": [{"data": {"device": None}}, 1]},
        "canvas.nodes.1: must be an object",
    ),
    "null_device_name_then_bad_node": (
        {"nodes": [_device_node(name=None), 1]},
        "canvas.nodes.1: must be an object",
    ),
    "absent_device_name_then_bad_node": (
        {"nodes": [{"id": "n1", "data": {"device": {"role": "dut"}}}, 1]},
        "canvas.nodes.1: must be an object",
    ),
    "null_data_then_bad_data": (
        {"nodes": [{"id": "n1", "data": None}, {"id": "n2", "data": 1}]},
        "canvas.nodes.1.data: must be an object",
    ),
    "null_device_then_bad_device": (
        {"nodes": [{"data": {"device": None}}, {"data": {"device": "x"}}]},
        "canvas.nodes.1.data.device: must be an object",
    ),
    "null_device_then_bad_device_name": (
        {"nodes": [{"data": {"device": None}}, _device_node(name=0, id="n2")]},
        "canvas.nodes.1.data.device.name: must be a string",
    ),
    "null_device_name_then_bad_device_name": (
        {"nodes": [_device_node(name=None), _device_node(name=1, id="n2")]},
        "canvas.nodes.1.data.device.name: must be a string",
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("kind", list(_BAD_CANVASES))
async def test_a_canvas_the_name_pass_cannot_read_is_a_rejected_row(user_client, dry_run, kind):
    canvas, reason = _BAD_CANVASES[kind]
    items, bad_index = _placed({"name": "  bad-lab  ", "canvas": canvas}, "middle")
    # Every device name in the good rows (none) and in the rejected record must stay
    # out of the one resolve call: the bad record is skipped by the name pass.
    with _resolver({}) as resolver:
        resp = await _import_json(user_client, items, dry_run=str(dry_run).lower())
    assert resp.status_code == 200, resp.text
    assert resp.json()["rows"] == _rows_with_reject(bad_index, reason, identity="  bad-lab  ")
    resolver.assert_not_called()
    await _assert_good_rows_landed(user_client, dry_run)


@pytest.mark.asyncio
async def test_a_rejected_record_is_left_out_of_the_name_resolution(admin_client):
    """The bad record names a device in a readable node; the name pass skips the whole
    record, so only the good record's names are sent to inventory."""
    bad = {"name": "bad-lab", "canvas": {"nodes": [_device_node(name="sw-hidden"), 1]}}
    good = {"name": "good-lab", "canvas": {"nodes": [_device_node()], "edges": []}}
    with _resolver({"switch-a": DEV_A}) as resolver:
        resp = await _import_json(admin_client, [bad, good])
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["identity"], r["reason"]) for r in resp.json()["rows"]] == [
        ("reject", "bad-lab", "canvas.nodes.1: must be an object"),
        ("create", "good-lab", None),
    ]
    resolver.assert_awaited_once_with(["switch-a"])


@pytest.mark.asyncio
async def test_a_non_admin_with_a_visibility_filter_gets_the_same_rejected_row(user_client):
    """The non-admin path with a real filter (an empty visible set) reaches the same
    shape check; the visibility read itself is unchanged."""
    with (
        patch(
            "app.services.bulk_service.resolve_caller_visibility",
            new=AsyncMock(return_value=set()),
        ),
        _resolver({}),
    ):
        resp = await _import_json(user_client, [1, {"name": "lab-a"}, {"name": 1}])
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["identity"], r["reason"]) for r in resp.json()["rows"]] == [
        ("reject", None, _ROW_NOT_AN_OBJECT),
        ("create", "lab-a", None),
        ("reject", None, _NAME_NOT_A_STRING),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "canvas",
    [
        None,
        {},
        {"nodes": None, "edges": []},
        {"nodes": [{"id": "n1"}], "edges": []},
        {"nodes": [{"id": "n1", "data": None}], "edges": []},
        {"nodes": [{"id": "n1", "data": {"device": None}}], "edges": []},
        {"nodes": [{"id": "n1", "data": {"device": {"name": None}}}], "edges": []},
        {"nodes": [{"id": "n1", "data": {"device": {}}}], "edges": []},
    ],
    ids=[
        "canvas_null",
        "canvas_empty",
        "nodes_null",
        "node_without_data",
        "data_null",
        "device_null",
        "device_name_null",
        "device_empty",
    ],
)
async def test_a_null_or_absent_part_passes_the_shape_check(user_client, canvas):
    resp = await _import_json(user_client, [{"name": "lab", "canvas": canvas}])
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["identity"]) for r in resp.json()["rows"]] == [("create", "lab")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("edges", "reason"),
    [
        ("e1", "canvas.edges: must be a list"),
        (1, "canvas.edges: must be a list"),
        ({"e1": {}}, "canvas.edges: must be a list"),
        ([1], "canvas.edges.0: must be an object"),
        ([None], "canvas.edges.0: must be an object"),
        (["e1"], "canvas.edges.0: must be an object"),
        ([{"id": "e1", "source": 1, "target": []}], "canvas.edges.0.source: must be a string"),
    ],
    ids=[
        "string",
        "int",
        "object",
        "edge_int",
        "edge_null",
        "edge_string",
        "edge_ends_not_strings",
    ],
)
async def test_an_edge_list_of_the_wrong_shape_is_a_rejected_row(user_client, edges, reason):
    """Edges are held to the same shape check as nodes (canvas_shape): a rejected
    row with a fixed reason, and the rest of the batch runs."""
    resp = await _import_json(
        user_client,
        [{"name": "lab", "canvas": {"nodes": [], "edges": edges}}, {"name": "lab-2"}],
    )
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["identity"], r["reason"]) for r in resp.json()["rows"]] == [
        ("reject", "lab", reason),
        ("create", "lab-2", None),
    ]


@pytest.mark.asyncio
async def test_a_committing_import_reports_the_topology_before_a_bad_item(user_client):
    """The issue's partial-write case: `[{"name": "T-ok"}, {"name": 1}]` wrote `T-ok`
    and answered 500 with no report. The report now says so."""
    resp = await _import_json(user_client, [{"name": "T-ok"}, {"name": 1}])
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["identity"]) for r in resp.json()["rows"]] == [
        ("create", "T-ok"),
        ("reject", None),
    ]
    assert await _topology_names(user_client) == ["T-ok"]


_NOT_TOPOLOGIES = "JSON import must be a list of topologies or an object with an 'items' list"


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    ("body", "detail"),
    [
        (1, _NOT_TOPOLOGIES),
        (1.5, _NOT_TOPOLOGIES),
        ("lab", _NOT_TOPOLOGIES),
        (True, _NOT_TOPOLOGIES),
        (None, _NOT_TOPOLOGIES),
        ({}, _NOT_TOPOLOGIES),
        ({"topologies": []}, _NOT_TOPOLOGIES),
        ({"items": 1}, "'items' must be a list"),
        ({"items": "lab"}, "'items' must be a list"),
        ({"items": None}, "'items' must be a list"),
        ({"items": {"name": "lab"}}, "'items' must be a list"),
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
    user_client, dry_run, body, detail
):
    resp = await _import_json(user_client, body, dry_run=str(dry_run).lower())
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": detail}
    assert await _topology_names(user_client) == []


# A CSV import the csv module cannot read (issue #1574) ------------------------------

_DEFAULT_FIELD_LIMIT = 131_072
_CSV_HEADER = "topology_name,source_device,source_port,target_device,target_port,layer"


async def _import_csv(client, text: str, *, dry_run: bool = False):
    return await client.post(
        "/topologies/import",
        params={"format": "csv", "dry_run": str(dry_run).lower()},
        files={"file": ("t.csv", io.BytesIO(text.encode()), "text/csv")},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [_DEFAULT_FIELD_LIMIT, _DEFAULT_FIELD_LIMIT + 1])
async def test_a_device_cell_past_the_field_limit_is_judged_not_a_500(user_client, length):
    device = "d" * length
    with _resolver({}):
        resp = await _import_csv(user_client, f"{_CSV_HEADER}\nlab,{device},,switch-b,,\n")
    assert resp.status_code == 200, resp.text
    [row] = resp.json()["rows"]
    assert (row["action"], row["identity"]) == ("reject", "lab")
    assert row["reason"] == f"unresolved device names: {device}, switch-b"


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
async def test_a_topology_name_past_the_field_limit_is_read(user_client, dry_run):
    """The reader reads the whole cell, and the row is then judged by its name's
    length like any other (TOPO-BULK-10)."""
    name = "t" * (_DEFAULT_FIELD_LIMIT + 1)
    resp = await _import_csv(
        user_client, f"{_CSV_HEADER}\n{name},,,,,\nlab,,,,,\n", dry_run=dry_run
    )
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["identity"], r["reason"]) for r in resp.json()["rows"]] == [
        ("reject", name, "name: must be at most 100 characters"),
        ("create", "lab", None),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("n" * 100, None),
        (" " + "n" * 99, None),
        (" " + "n" * 100, "name: must be at most 100 characters"),
        ("n" * 101, "name: must be at most 100 characters"),
        ("m" * 255, "name: must be at most 100 characters"),
        ("o" * 256, "name: must be at most 100 characters"),
        ("a\x00b", "name: must not hold a NUL character"),
        ("\x00", "name: must not hold a NUL character"),
    ],
    ids=["100", "100_with_a_space", "100_and_a_space", "101", "255", "256", "nul", "only_nul"],
)
async def test_a_topology_name_is_held_to_the_topology_routes_bound(user_client, name, reason):
    """The import's name bound is `TopologyCreate`'s: at most 100 characters, a space
    at either end counted, and no NUL; past it the row is rejected with a reason naming the
    field, and the other rows import."""
    resp = await _import_json(user_client, [{"name": name}, {"name": "other"}], dry_run="true")
    assert resp.status_code == 200, resp.text
    rows = [(r["action"], r["reason"]) for r in resp.json()["rows"]]
    assert rows == [("create" if reason is None else "reject", reason), ("create", None)]


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", ["true", "false"])
async def test_a_long_name_is_refused_even_when_it_names_an_existing_topology(user_client, dry_run):
    """A topology stored with a name over the bound (before the routes held one) is
    not updated through the import: the row naming it is rejected by its length,
    and the stored row is left as it was."""
    name = "n" * 150
    seeded = {"nodes": [], "edges": [], "marker": "kept"}
    tid = await _seed_topology(name, USER_ID, seeded)
    resp = await _import_json(
        user_client, [{"name": name, "canvas": {"nodes": [], "edges": []}}], dry_run=dry_run
    )
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["reason"]) for r in resp.json()["rows"]] == [
        ("reject", "name: must be at most 100 characters")
    ]
    async with TestSessionLocal() as session:
        stored = await session.get(Topology, uuid.UUID(tid))
        assert (stored.name, stored.canvas_data) == (name, seeded)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
@pytest.mark.parametrize("dry_run", [True, False])
async def test_every_line_ending_imports_the_same_topologies(user_client, ending, dry_run):
    text = ending.join([_CSV_HEADER, "lab-a,,,,,", "lab-b,,,,,"]) + ending
    resp = await _import_csv(user_client, text, dry_run=dry_run)
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["identity"]) for r in resp.json()["rows"]] == [
        ("create", "lab-a"),
        ("create", "lab-b"),
    ]
    assert await _topology_names(user_client) == ([] if dry_run else ["lab-a", "lab-b"])


@pytest.mark.asyncio
async def test_a_cr_only_csv_with_edges_imports_its_wiring(admin_client):
    """A whole file with classic Mac line endings: each line is an edge row."""
    await _seed_connection()
    text = "\r".join([_CSV_HEADER, "lab,switch-a,eth0,switch-b,eth0,L1"]) + "\r"
    with _resolver({"switch-a": DEV_A, "switch-b": DEV_B}):
        resp = await _import_csv(admin_client, text)
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["identity"]) for r in resp.json()["rows"]] == [("create", "lab")]
    exported = await admin_client.get("/topologies/export", params={"format": "csv"})
    assert exported.text.splitlines()[1].startswith("lab,switch-a,eth0,switch-b,eth0,L1,")


@pytest.mark.asyncio
async def test_a_bare_cr_in_an_unquoted_cell_ends_the_line(user_client):
    resp = await _import_csv(user_client, f"{_CSV_HEADER}\r\nlab-a\rlab-b,,,,,\r\n")
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["identity"]) for r in resp.json()["rows"]] == [
        ("create", "lab-a"),
        ("create", "lab-b"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "rows"),
    [
        (f"{_CSV_HEADER}\nla\x00b,,,,,\n", 1),
        (f'{_CSV_HEADER}\n"lab,,,,,\n', 1),
        (f'{_CSV_HEADER}\nla"b,,,,,\n', 1),
        (f'{_CSV_HEADER}\n"la"b,,,,,\n', 1),
        (f"{_CSV_HEADER}\nlab,,,,,,extra\n", 1),
        ("", 0),
        (f"{_CSV_HEADER}\n", 0),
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
async def test_csv_the_module_reads_leniently_is_judged_not_a_500(user_client, text, rows):
    resp = await _import_csv(user_client, text)
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["total"] == len(report["rows"]) == rows


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    ("text", "line"),
    [
        (f"{_CSV_HEADER},a_very_long_extra_column\nlab,,,,,\n", 1),
        (f"{_CSV_HEADER}\nlab-a,,,,,\nlab-b,,,,,\nlab-c-is-too-long,,,,,\n", 4),
        (f'{_CSV_HEADER}\n"lab\r\nx",,,,,\nlab-c-is-too-long,,,,,\n', 4),
        (f"{_CSV_HEADER}\rlab-a,,,,,\rlab-c-is-too-long,,,,,\r", 3),
    ],
    ids=["header", "fourth_line", "after_a_multiline_cell", "cr_lines"],
)
async def test_a_csv_the_module_refuses_is_a_fixed_422_and_writes_nothing(
    user_client, monkeypatch, dry_run, text, line
):
    """The csv module is made to refuse a real cell by holding its field limit at 13
    characters (the longest header cell, `topology_name`); its own `csv.Error` then
    reaches the route. The rows before the refused line are not written either."""
    from herd_common import csv_import

    monkeypatch.setattr(csv_import, "_field_limit_for", lambda text: 13)
    resp = await _import_csv(user_client, text, dry_run=dry_run)
    assert resp.status_code == 422, resp.text
    assert resp.json() == {
        "detail": f"Invalid CSV: line {line} could not be read; fix it and retry"
    }
    assert await _topology_names(user_client) == []
    assert await _count_versions() == 0


# The parse and the rendering run off the event loop (issue #1417) --------------------
#
# The import's decode, parse, surrogate scan, shape check, and device-name collection
# (`_read_import`), and the export's records and body (`render_export`), run on a bulk
# worker thread (`herd_common.bulk_work.run_bulk_work`). Each overlap is staged with
# events, never a sleep: the parse blocks on a `threading.Event` the test sets, and the
# test waits for its signal off the loop.

_OFF_LOOP_WAIT = 10.0


async def _signalled(event: threading.Event) -> bool:
    return await asyncio.to_thread(event.wait, _OFF_LOOP_WAIT)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fmt", "parser", "body"),
    [
        ("json", "parse_json_topologies", b"[]"),
        ("csv", "parse_csv_topologies", (_CSV_HEADER + "\n").encode()),
    ],
)
async def test_another_request_is_served_while_an_import_parse_is_held(
    user_client, monkeypatch, fmt, parser, body
):
    """The parse runs on a thread that is not the loop's, and while it is held the
    service answers another request. Mutation-checked: calling `_read_import` directly
    in `import_topologies` (on the loop) fails this."""
    from app.services import bulk_service

    loop_thread = threading.get_ident()
    entered = threading.Event()
    release = threading.Event()
    parse_threads: list[int] = []
    real_parse = getattr(bulk_service, parser)

    def held_parse(raw):
        parse_threads.append(threading.get_ident())
        entered.set()
        assert release.wait(_OFF_LOOP_WAIT), "the parse was never released"
        return real_parse(raw)

    monkeypatch.setattr(bulk_service, parser, held_parse)
    importing = asyncio.create_task(
        user_client.post(
            "/topologies/import",
            params={"format": fmt},
            files={"file": (f"t.{fmt}", io.BytesIO(body), "text/plain")},
        )
    )
    try:
        assert await _signalled(entered), "the parse never started"
        health = await user_client.get("/health")
        assert health.status_code == 200
        assert not importing.done()
    finally:
        release.set()
    resp = await importing
    assert resp.status_code == 200, resp.text
    assert resp.json()["total"] == 0
    assert parse_threads and parse_threads[0] != loop_thread


@pytest.mark.asyncio
async def test_the_device_names_are_collected_with_the_parse(user_client):
    """The names `_read_import` collects off the loop are the ones the resolver is
    asked for, and a record rejected for its shape adds none."""
    items = [
        {"name": "lab", "canvas": _canvas_with_names()},
        {"name": "bad", "canvas": {"nodes": "not-a-list"}},
    ]
    with _resolver({}) as resolve:
        resp = await _import_json(user_client, items, dry_run="true")
    assert resp.status_code == 200, resp.text
    resolve.assert_awaited_once_with(["switch-a", "switch-b"])
    assert [(r["identity"], r["action"]) for r in resp.json()["rows"]] == [
        ("lab", "reject"),
        ("bad", "reject"),
    ]


@pytest.mark.asyncio
async def test_each_record_is_judged_once_with_the_parse(user_client, monkeypatch):
    """Each record's shape reason is computed once, on the parse's worker thread,
    and the row loop rejects by that reason without judging the canvas again."""
    from app.services import bulk_service

    loop_thread = threading.get_ident()
    calls: list[int] = []
    real_reason = bulk_service._record_shape_reason
    real_problem = bulk_service.canvas_problem

    def recording_reason(rec):
        calls.append(threading.get_ident())
        return real_reason(rec)

    def recording_problem(canvas):
        calls.append(threading.get_ident())
        return real_problem(canvas)

    monkeypatch.setattr(bulk_service, "_record_shape_reason", recording_reason)
    monkeypatch.setattr(bulk_service, "canvas_problem", recording_problem)
    items = [
        {"name": "lab", "canvas": {"nodes": [{"id": "n1"}], "edges": []}},
        {"name": "bad", "canvas": {"nodes": "not-a-list"}},
        {"name": "other"},
    ]
    with _resolver({}):
        resp = await _import_json(user_client, items, dry_run="true")
    assert resp.status_code == 200, resp.text
    assert [(r["identity"], r["action"], r["reason"]) for r in resp.json()["rows"]] == [
        ("lab", "create", None),
        ("bad", "reject", "canvas.nodes: must be a list"),
        ("other", "create", None),
    ]
    # One reason and one canvas check per record, none on the loop's thread.
    assert len(calls) == 2 * len(items)
    assert loop_thread not in calls


class _RefusingExecutor(concurrent.futures.ThreadPoolExecutor):
    """A default executor that fails any work handed to it."""

    def submit(self, *args, **kwargs):
        raise AssertionError("work was handed to the default executor")


@pytest.mark.asyncio
async def test_the_import_never_takes_the_default_executor(user_client):
    """The default executor is the one `loop.getaddrinfo` resolves names on (issue
    #1416)."""
    loop = asyncio.get_running_loop()
    loop.set_default_executor(_RefusingExecutor())
    try:
        resp = await _import_json(user_client, [{"name": "lab"}])
    finally:
        loop.set_default_executor(concurrent.futures.ThreadPoolExecutor())
    assert resp.status_code == 200, resp.text
    assert [(r["identity"], r["action"]) for r in resp.json()["rows"]] == [("lab", "create")]


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["csv", "json"])
async def test_an_export_is_rendered_off_the_loop(admin_client, monkeypatch, fmt):
    """The body is the one the renderer gives, and both the read of the canvases
    (`read_export`: the shape check and the devices to name) and the render run on a
    thread that is not the loop's. Mutation-checked: calling either directly in the route
    fails this."""
    from app.routes import bulk as bulk_router

    await _seed_topology("lab", ADMIN_ID, _canvas_with_ids())
    expected = await admin_client.get("/topologies/export", params={"format": fmt})
    assert expected.status_code == 200
    loop_thread = threading.get_ident()
    ran: list[tuple[str, bool]] = []

    def record(step: str) -> None:
        real = getattr(bulk_router, step)

        def recording(*args):
            ran.append((step, threading.get_ident() == loop_thread))
            return real(*args)

        monkeypatch.setattr(bulk_router, step, recording)

    record("read_export")
    record("render_export")
    resp = await admin_client.get("/topologies/export", params={"format": fmt})
    assert resp.status_code == 200
    assert resp.content == expected.content
    assert resp.headers["content-type"] == expected.headers["content-type"]
    assert resp.headers["content-disposition"] == expected.headers["content-disposition"]
    assert ran == [("read_export", False), ("render_export", False)]
    assert "lab" in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["csv", "json"])
async def test_an_export_holds_no_connection_while_it_renders(admin_client, monkeypatch, fmt):
    """While the render is held on its thread, the request has given its pooled
    connection back, the topologies it renders are still readable (closed, not
    expired), and the body is the one the render gives. Mutation-checked: removing
    the `await db.close()` from `export_topologies` fails this."""
    from app.routes import bulk as bulk_router
    from sqlalchemy import event

    await _seed_topology("lab", ADMIN_ID, _canvas_with_ids())
    expected = await admin_client.get("/topologies/export", params={"format": fmt})
    assert expected.status_code == 200
    entered = threading.Event()
    release = threading.Event()
    real = bulk_router.render_export
    count = {"out": 0, "seen": 0}

    def checkout(*_args):
        count["out"] += 1
        count["seen"] += 1

    def checkin(*_args):
        count["out"] -= 1

    def held(*args):
        entered.set()
        assert release.wait(_OFF_LOOP_WAIT), "the render was never released"
        return real(*args)

    monkeypatch.setattr(bulk_router, "render_export", held)
    pool = test_engine.sync_engine.pool
    event.listen(pool, "checkout", checkout)
    event.listen(pool, "checkin", checkin)
    try:
        exporting = asyncio.create_task(
            admin_client.get("/topologies/export", params={"format": fmt})
        )
        try:
            assert await _signalled(entered), "the render never started"
            held_out = count["out"]
        finally:
            release.set()
        resp = await exporting
    finally:
        event.remove(pool, "checkout", checkout)
        event.remove(pool, "checkin", checkin)
    assert count["seen"] > 0
    assert held_out == 0
    assert resp.status_code == 200
    assert resp.content == expected.content
    assert "lab" in resp.text


# However the upload is sent, the file bound holds (issue #1417) ------------------------


def _multipart(file_bytes: bytes) -> tuple[bytes, dict[str, str]]:
    """The multipart body httpx builds for one file, and its content type."""
    request = httpx.Request(
        "POST", "http://test/", files={"file": ("t.json", file_bytes, "application/json")}
    )
    return request.read(), {"content-type": request.headers["content-type"]}


async def _chunks(body: bytes, size: int = 4096):
    for start in range(0, len(body), size):
        yield body[start : start + size]


@pytest.mark.asyncio
async def test_a_streamed_upload_with_no_length_is_held_to_the_exact_file_bound(
    user_client, monkeypatch
):
    """Sent chunked, with no Content-Length, a file at the bound is read and one a
    byte over it is the 413 naming the bound."""
    from app.routes import bulk as bulk_router

    file_bytes = b"[" + b" " * 9000 + b"]"
    body, headers = _multipart(file_bytes)

    monkeypatch.setattr(bulk_router, "IMPORT_UPLOAD_BYTES", len(file_bytes))
    at = await user_client.post(
        "/topologies/import", params={"format": "json"}, content=_chunks(body), headers=headers
    )
    assert at.status_code == 200, at.text
    assert at.json()["total"] == 0

    monkeypatch.setattr(bulk_router, "IMPORT_UPLOAD_BYTES", len(file_bytes) - 1)
    over = await user_client.post(
        "/topologies/import", params={"format": "json"}, content=_chunks(body), headers=headers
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


# A row updates the topology it came from, or none (issue #2382) --------------------------
#
# The export carries each topology's id. `_import_as` and the table below go through the
# real routes; every stored column of every topology and version is compared.


@contextlib.asynccontextmanager
async def _client_as(caller: str):
    app.dependency_overrides[get_current_user_payload] = lambda: lab.CALLERS[caller]
    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            with lab.lab_services():
                yield ac
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("caller", sorted(lab.CALLERS))
async def test_an_export_of_names_an_import_could_confuse_changes_nothing_stored(caller, fmt):
    """Every name three times, twice with one owner and once with another, each on a
    canvas of its own: whoever imports the export back, each row is an update of its own
    topology that writes nothing, or, for a topology the caller may not update, the
    not_authorized reject."""
    await lab.cable_every_pair(TestSessionLocal)
    owners = {}
    for n, (name, owner) in enumerate(
        itertools.product(lab.NAMES, (lab.ONE, lab.ONE, lab.TWO)),
    ):
        first, second = list(itertools.permutations(lab.DEVICES, 2))[n % 12]
        canvas = lab.pair_canvas(first, second, x=n)
        owners[await lab.store(TestSessionLocal, name, owner, canvas)] = owner
    async with _client_as(caller) as client:
        rows = await lab.assert_round_trip_changes_nothing(client, TestSessionLocal, fmt)
    who = lab.CALLERS[caller]
    mine = [o for o in owners.values() if who["role"] == "admin" or o is who]
    assert collections.Counter((r["action"], r["reason"]) for r in rows) == collections.Counter(
        {("update", None): len(mine), ("reject", NOT_OWNED_REASON): len(owners) - len(mine)}
    )
    names = collections.Counter(name for name in lab.NAMES for _ in range(3) if name.strip())
    assert collections.Counter(r["identity"] for r in rows if r["identity"]) == names


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("kind", sorted(lab.CANVASES))
async def test_an_export_imported_back_changes_no_canvas_of_any_kind(kind, fmt):
    """What a format leaves out (in a CSV: positions, a device with no line, a network
    element; in both: the id of a device with no name) is not lost to an unchanged
    import. Another user's reservation is never asked about, since nothing changes."""
    await lab.cable_every_pair(TestSessionLocal)
    await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.CANVASES[kind])
    async with _client_as("one") as client:
        with lab.lab_services() as lock:
            rows = await lab.assert_round_trip_changes_nothing(client, TestSessionLocal, fmt)
    lock.assert_not_awaited()
    has_line = bool((lab.CANVASES[kind] or {}).get("edges"))
    assert [(r["action"], r["identity"]) for r in rows] == (
        [("update", "Lab")] if fmt == "json" or has_line else []
    )


_UNKNOWN_ID = str(uuid.uuid4())


def _taken(name):
    return (
        f"no topology here has this row's id, but one is named {name!r}; remove the id to "
        "update that one by its name, or give the new topology another name"
    )


def _ambiguous(name):
    return (
        f"more than one topology is named {name!r}, and this row has no id to say which one it "
        "is; add its id, which an export writes"
    )


def _outer_space(name, stored):
    return (
        f"no topology is named {name!r}, but one is named {stored!r}, and the names differ only "
        "by a space at the start or end; correct the name, or give a new topology another name"
    )


def _anothers_name(stored, name):
    return (
        f"the id is that of the topology named {stored!r}, not {name!r}; correct the name to "
        "update that topology, or remove the id"
    )


# What is stored (name, owner), who imports, the row (the index of the stored topology its
# id is, "unknown", or None for no id; and its name), and what the row does: the index of
# the topology it updates, "create", or its reason. `csv` holds the outcome where a CSV row
# differs.
_L1, _L2, _S1, _S2 = ("Lab", "one"), ("Lab", "two"), ("Lab ", "one"), ("Lab ", "two")
_ROW_TABLE = [
    # The row has the id of a stored topology.
    ("id_own", [_L1], "one", (0, "Lab"), 0, None),
    ("id_first_of_two", [_L1, _L1], "one", (0, "Lab"), 0, None),
    ("id_second_of_two", [_L1, _L1], "one", (1, "Lab"), 1, None),
    ("id_own_beside_anothers", [_L2, _L1], "one", (1, "Lab"), 1, None),
    ("id_spaced_name", [_L1, _S1], "one", (1, "Lab "), 1, None),
    ("id_admin", [_L1, _L2], "admin", (1, "Lab"), 1, None),
    ("id_blank_name", [("  ", "one")], "one", (0, "  "), 0, None),
    ("id_anothers", [_L2], "one", (0, "Lab"), NOT_OWNED_REASON, None),
    ("id_anothers_beside_own", [_L2, _L1], "one", (0, "Lab"), NOT_OWNED_REASON, None),
    ("id_anothers_other_name", [_L2], "one", (0, "Mine"), NOT_OWNED_REASON, None),
    ("id_other_name", [_L1], "one", (0, "New"), _anothers_name("Lab", "New"), None),
    ("id_spaced_other_name", [_L1], "one", (0, "Lab "), _anothers_name("Lab", "Lab "), None),
    ("id_no_name", [_L1], "one", (0, ""), "missing required field: name", None),
    # No topology has the row's id.
    ("unknown_new", [], "one", ("unknown", "Lab"), "create", None),
    ("unknown_new_spaced", [], "one", ("unknown", "Lab "), "create", None),
    ("unknown_beside_spaced", [_S1], "one", ("unknown", "Lab"), "create", None),
    ("unknown_own_name", [_L1], "one", ("unknown", "Lab"), _taken("Lab"), None),
    ("unknown_admin", [_L2], "admin", ("unknown", "Lab"), _taken("Lab"), None),
    ("unknown_two", [_L1, _L1], "one", ("unknown", "Lab"), _taken("Lab"), None),
    ("unknown_anothers_name", [_L2], "one", ("unknown", "Lab"), NOT_OWNED_REASON, None),
    ("unknown_spaced", [_L1], "one", ("unknown", "Lab "), _outer_space("Lab ", "Lab"), None),
    ("unknown_blank", [], "one", ("unknown", "  "), "missing required field: name", None),
    # The row has no id.
    ("name_new", [], "one", (None, "Lab"), "create", None),
    ("name_new_spaced", [], "one", (None, " Lab"), "create", None),
    ("name_other_case", [_L1], "one", (None, "lab"), "create", None),
    ("name_beside_spaced", [_S1], "one", (None, "Lab"), "create", None),
    ("name_own", [_L1], "one", (None, "Lab"), 0, None),
    ("name_own_spaced", [_L1, _S1], "one", (None, "Lab "), 1, None),
    ("name_own_blank", [(" ", "one"), ("  ", "one")], "one", (None, "  "), 1, None),
    ("name_admin", [_L2], "admin", (None, "Lab"), 0, None),
    ("name_own_beside_anothers", [_L2, _L1], "one", (None, "Lab"), 1, _ambiguous("Lab")),
    ("name_own_beside_three", [_L2, _L2, _L2, _L1], "one", (None, "Lab"), 3, _ambiguous("Lab")),
    ("name_two_own", [_L1, _L1], "one", (None, "Lab"), _ambiguous("Lab"), None),
    ("name_admin_two_owners", [_L1, _L2], "admin", (None, "Lab"), _ambiguous("Lab"), None),
    ("name_anothers", [_L2], "one", (None, "Lab"), NOT_OWNED_REASON, None),
    ("name_anothers_two", [_L2, _L2], "one", (None, "Lab"), NOT_OWNED_REASON, None),
    ("name_spaced", [_L1], "one", (None, "Lab "), _outer_space("Lab ", "Lab"), None),
    ("name_spaced_both_ends", [_L1], "one", (None, "\tLab "), _outer_space("\tLab ", "Lab"), None),
    ("name_spaced_anothers", [_L2], "one", (None, "Lab "), _outer_space("Lab ", "Lab"), None),
    ("name_own_beside_spaced_two", [_S2, _S2, _L1], "one", (None, "Lab"), 2, None),
    ("name_blank", [], "one", (None, " "), "missing required field: name", None),
]


def _row_file(fmt: str, rows: list[tuple[str | None, str]]) -> bytes:
    """A file of one topology per `(id, name)`, each a line from `led` to `led `, which no
    stored canvas of the table holds."""
    if fmt == "json":
        canvas = lab.pair_canvas("led", "led ")
        return json.dumps([{"id": i, "name": name, "canvas": canvas} for i, name in rows]).encode()
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow([*_CSV_HEADER.split(","), "topology_id"])
    for i, name in rows:
        writer.writerow([name, "led", "p", "led ", "p", "L1", i])
    return out.getvalue().encode()


def _device_names(canvas: dict) -> list[str]:
    return [node["data"]["device"]["name"] for node in canvas["nodes"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize(
    ("in_store", "caller", "row", "outcome", "outcome_csv"),
    [pytest.param(*case[1:], id=case[0]) for case in _ROW_TABLE],
)
async def test_a_row_updates_the_topology_it_names_and_no_other(
    in_store, caller, row, outcome, outcome_csv, fmt
):
    """The table: the row's report, dry run and commit alike, and every stored column of
    every topology but the one the row updates what it was."""
    await lab.cable_every_pair(TestSessionLocal)
    ids = [
        await lab.store(
            TestSessionLocal, name, lab.CALLERS[owner], lab.pair_canvas("sw-a", "sw-b", x=n)
        )
        for n, (name, owner) in enumerate(in_store)
    ]
    which, name = row
    row_id = {None: None, "unknown": _UNKNOWN_ID}.get(which) if which not in (0, 1) else ids[which]
    outcome = outcome_csv if fmt == "csv" and outcome_csv is not None else outcome
    action = "update" if isinstance(outcome, int) else outcome
    reason = None if action in ("update", "create") else outcome
    before = await lab.stored(TestSessionLocal)
    async with _client_as(caller) as client:
        content = _row_file(fmt, [(row_id, name)])
        dry = await lab.import_file(client, content, fmt, True)
        assert await lab.stored(TestSessionLocal) == before
        assert await lab.import_file(client, content, fmt, False) == dry
    [reported] = dry
    assert (reported["action"], reported["reason"]) == (
        ("reject", reason) if reason else (action, None)
    )
    assert reported["identity"] == (name if name.strip() else None)

    after = await lab.stored(TestSessionLocal)
    new = {i: row for i, row in after.items() if i not in before}
    changed = [n for n, i in enumerate(ids) if after[i] != before[i]]
    assert changed == ([outcome] if action == "update" else [])
    assert [(t["name"], str(t["created_by"])) for t in new.values()] == (
        [(name, lab.CALLERS[caller]["sub"])] if action == "create" else []
    )
    for written in [after[ids[n]] for n in changed] + list(new.values()):
        assert written["name"] == written["versions"][-1]["name"] == name
        assert _device_names(written["canvas_data"]) == ["led", "led "]
        assert len(written["versions"]) == (2 if changed else 1)


def _same_name(name):
    return (
        f"another topology in this file is also named {name!r}, and this one has no id to tell "
        "them apart; add its id, which an export writes, or give it another name"
    )


_SAME_ID = (
    "more than one topology in this file has this id; keep the id on the topology it belongs "
    "to and remove it from the others"
)
_OTHER_UNKNOWN_ID = str(uuid.uuid4())
_REJECTED_LAB_LINES = (
    "other lines named 'Lab' were rejected and may belong to this topology; "
    "correct them, or remove them if they belong to another topology, and import again"
)


def _loose_lines(name):
    return (
        f"other lines of this file are also named {name!r} and have no valid topology_id, so "
        "they may belong to this topology; give every line the topology_id of its topology, or "
        "another name"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize(
    ("rows", "outcomes"),
    [
        ([("own", "Lab"), ("own", "Copy")], [_SAME_ID, _SAME_ID]),
        ([("OWN", "Lab"), ("own", "Copy")], [_SAME_ID, _SAME_ID]),
        ([("own", "Lab"), (None, "Lab")], ["update", _same_name("Lab")]),
        ([(None, "Lab"), ("own", "Lab")], [_same_name("Lab"), "update"]),
        (
            [("own", "Lab"), ("own", "Copy"), (None, "Lab")],
            [_SAME_ID, _SAME_ID, _same_name("Lab")],
        ),
        (
            [("own", "Lab"), (_UNKNOWN_ID, "Lab")],
            {
                "json": ["update", _taken("Lab")],
                "csv": [_REJECTED_LAB_LINES, _taken("Lab")],
            },
        ),
        ([(None, "New"), (_UNKNOWN_ID, "New")], [_same_name("New"), "create"]),
        ([(_UNKNOWN_ID, "New"), (_OTHER_UNKNOWN_ID, "New")], ["create", "create"]),
        ([(_UNKNOWN_ID, "New"), (_OTHER_UNKNOWN_ID, "New ")], ["create", "create"]),
        ([(None, "New"), (None, "New ")], ["create", _outer_space("New ", "New")]),
        ([(_UNKNOWN_ID, "New"), (None, "New ")], ["create", _outer_space("New ", "New")]),
        ([(None, "New"), (_UNKNOWN_ID, "New ")], ["create", "create"]),
        ([(None, "New "), (None, "New")], ["create", "create"]),
    ],
    ids=[
        "one_id_two_names",
        "one_id_spelled_two_ways",
        "an_id_and_none",
        "none_and_an_id",
        "one_id_two_names_and_none",
        "an_id_and_an_unknown_one",
        "none_and_an_unknown_id",
        "two_unknown_ids",
        "two_unknown_ids_apart_by_a_space",
        "none_apart_by_a_space",
        "an_unknown_id_and_none_apart_by_a_space",
        "none_and_an_unknown_id_apart_by_a_space",
        "none_apart_by_a_space_spaced_first",
    ],
)
async def test_two_topologies_of_one_file_never_write_the_same_one(rows, outcomes, fmt):
    await lab.cable_every_pair(TestSessionLocal)
    own = await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    named = {"own": own, "OWN": own.upper()}
    if isinstance(outcomes, dict):
        outcomes = outcomes[fmt]
    if fmt == "csv":
        # The lines with no id may belong to the topology of their name that has one.
        loose = {name for i, name in rows if i is None}
        outcomes = [
            _loose_lines(name)
            if i is not None and name in loose and outcome != _SAME_ID
            else outcome
            for (i, name), outcome in zip(rows, outcomes, strict=True)
        ]
    content = _row_file(fmt, [(named.get(i, i), name) for i, name in rows])
    before = await lab.stored(TestSessionLocal)
    async with _client_as("one") as client:
        dry = await lab.import_file(client, content, fmt, True)
        assert await lab.stored(TestSessionLocal) == before
        assert await lab.import_file(client, content, fmt, False) == dry
    assert [r["reason"] or r["action"] for r in dry] == outcomes
    after = await lab.stored(TestSessionLocal)
    assert (after[own] != before[own]) == ("update" in outcomes)
    created = sorted(t["name"] for i, t in after.items() if i != own)
    assert created == sorted(
        n for (_, n), outcome in zip(rows, outcomes, strict=True) if outcome == "create"
    )
    assert max(len(t["versions"]) for t in after.values()) <= 2


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_a_superadmin_updates_another_users_topology_and_is_named_as_its_editor(fmt):
    await lab.cable_every_pair(TestSessionLocal)
    tid = await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    with patch.dict(lab.CALLERS, {"super": lab.SUPERADMIN}):
        async with _client_as("super") as client:
            [row] = await lab.import_file(client, _row_file(fmt, [(tid, "Lab")]), fmt, False)
    assert (row["action"], row["reason"]) == ("update", None)
    after = (await lab.stored(TestSessionLocal))[tid]
    assert (str(after["created_by"]), str(after["modified_by"])) == (
        lab.ONE["sub"],
        lab.SUPERADMIN["sub"],
    )


@pytest.mark.asyncio
async def test_an_export_lists_topologies_of_one_name_by_id():
    ids = [uuid.UUID(int=n) for n in (30, 10, 20)]
    async with TestSessionLocal() as session:
        for tid in ids:
            session.add(Topology(id=tid, name="Lab", created_by=uuid.uuid4(), owner_name="o"))
            await session.commit()
    async with _client_as("one") as client:
        exported = json.loads(await lab.export_file(client, "json"))
    assert [item["id"] for item in exported["items"]] == [str(tid) for tid in sorted(ids)]


@pytest.mark.asyncio
async def test_a_row_that_fails_in_its_write_leaves_nothing_for_the_next_row_to_store():
    """The first row's update raises after the topology was changed in the session; the
    second row's create commits, and only itself."""
    await lab.cable_every_pair(TestSessionLocal)
    tid = await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    before = await lab.stored(TestSessionLocal)
    fail = AsyncMock(side_effect=RuntimeError("boom"))
    async with _client_as("one") as client:
        with patch("app.services.bulk_service.commit_with_new_version", new=fail):
            rows = await lab.import_file(
                client, _row_file("json", [(tid, "Lab"), (None, "New")]), "json", False
            )
    assert [(r["action"], r["reason"]) for r in rows] == [
        ("reject", "row could not be imported: RuntimeError"),
        ("create", None),
    ]
    after = await lab.stored(TestSessionLocal)
    assert after[tid] == before[tid]
    assert len(after) == 2


@pytest.mark.asyncio
async def test_what_a_row_holds_is_judged_before_what_its_file_holds():
    """Two rows of one name with no id, one with a canvas that has no shape: each is told
    its own trouble, and the good one still counts the bad one's name."""
    good = {"name": "New", "canvas": lab.pair_canvas("sw-a", "sw-b")}
    async with _client_as("one") as client:
        rows = await lab.import_file(client, [good, {"name": "New", "canvas": 7}], "json", False)
    assert [r["reason"] for r in rows] == [_same_name("New"), "canvas: must be an object"]
    assert await lab.stored(TestSessionLocal) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["New", "Lab"])
async def test_a_json_file_with_one_name_twice_and_no_id_writes_neither(name):
    """A CSV cannot hold this: its lines of one name are one topology."""
    await lab.cable_every_pair(TestSessionLocal)
    await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    before = await lab.stored(TestSessionLocal)
    content = _row_file("json", [(None, name), (None, name)])
    async with _client_as("one") as client:
        for dry_run in (True, False):
            rows = await lab.import_file(client, content, "json", dry_run)
            assert [(r["action"], r["reason"]) for r in rows] == [("reject", _same_name(name))] * 2
    assert await lab.stored(TestSessionLocal) == before


_NOT_AN_ID = (
    "id: must be a topology id as an export writes it; without one, the row is matched by its name"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fmt", "bad"),
    [
        *(("json", bad) for bad in ("", "Lab", 7, 0, False, [], {}, _UNKNOWN_ID[:-1], "\x00")),
        *(("csv", bad) for bad in ("Lab", "7", _UNKNOWN_ID[:-1], "'=1")),
    ],
)
async def test_an_id_that_is_not_one_rejects_its_row(fmt, bad):
    """The row is never matched by its name instead, and no part of the value is echoed."""
    await lab.cable_every_pair(TestSessionLocal)
    await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    before = await lab.stored(TestSessionLocal)
    async with _client_as("one") as client:
        rows = await lab.import_file(client, _row_file(fmt, [(bad, "Lab")]), fmt, False)
    assert rows == [{"row": 0, "action": "reject", "identity": "Lab", "reason": _NOT_AN_ID}]
    assert await lab.stored(TestSessionLocal) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_a_file_from_another_herd_creates_each_topology_once(fmt):
    """Ids this instance does not have: every topology is created, the ones that share a
    name too, and a second import of the same file changes nothing here."""
    await lab.cable_every_pair(TestSessionLocal)
    names = ("Lab", "Lab", "Lab ", " Lab", "Other")
    pairs = list(itertools.permutations(lab.DEVICES, 2))
    for name, (a, b) in zip(names, pairs, strict=False):
        await lab.store(TestSessionLocal, name, lab.ONE, lab.pair_canvas(a, b))
    async with _client_as("two") as client:
        exported = await lab.export_file(client, fmt)
        async with TestSessionLocal() as session:
            await session.execute(delete(TopologyVersion))
            await session.execute(delete(Topology))
            await session.commit()
        dry = await lab.import_file(client, exported, fmt, True)
        assert await lab.import_file(client, exported, fmt, False) == dry
        assert [r["action"] for r in dry] == ["create"] * 5
        created = await lab.stored(TestSessionLocal)
        assert sorted(
            (t["name"], *_device_names(t["canvas_data"])) for t in created.values()
        ) == sorted((name, a, b) for name, (a, b) in zip(names, pairs, strict=False))

        again = await lab.import_file(client, exported, fmt, False)
        assert sorted((r["action"], r["reason"]) for r in again) == sorted(
            ("reject", _taken(name)) for name in names
        )
        assert await lab.stored(TestSessionLocal) == created


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "outcome", "statements"),
    [
        ("Lab", _taken("Lab"), 20 * 2),
        ("Lab ", _outer_space("Lab ", "Lab"), 20 * 3),
        ("New", "create", 2 + 19),
        ("New ", "create", 3 + 19 * 2),
    ],
)
async def test_a_row_reads_at_most_two_topologies_of_its_name(name, outcome, statements):
    """Thousands of topologies may share a name, here or in one file. Whether a row finds
    twenty of its name stored, or as many as the file's earlier rows created, it sends at
    most three queries on topologies (by its id, by its name unless an earlier row created
    one of it, and by its name less the spaces at its ends when it has any) and reads at
    most two of them. Counted, never timed."""
    await lab.cable_every_pair(TestSessionLocal)
    for _ in range(20):
        await lab.store(TestSessionLocal, "Lab", lab.ONE, None)
    content = _row_file("json", [(str(uuid.uuid4()), name) for _ in range(20)])
    seen = collections.Counter()

    def note_statement(_conn, _cursor, statement, *_rest):
        seen["statements"] += statement.startswith("SELECT") and "FROM topologies" in statement

    def note_topology(_topology, _context):
        # Counted, not kept: a topology kept alive is not read from the database again.
        seen["topologies"] += 1

    event.listen(test_engine.sync_engine, "before_cursor_execute", note_statement)
    event.listen(Topology, "load", note_topology)
    try:
        async with _client_as("one") as client:
            rows = await lab.import_file(client, content, "json", False)
    finally:
        event.remove(Topology, "load", note_topology)
        event.remove(test_engine.sync_engine, "before_cursor_execute", note_statement)
    assert [r["reason"] or r["action"] for r in rows] == [outcome] * 20
    assert seen["statements"] == statements
    assert seen["topologies"] <= 2 * len(rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_a_file_never_overwrites_a_topology_that_took_the_name_since(fmt):
    """`Lab` is exported and deleted, and another `Lab` is drawn: the row came from the
    first, so it does not touch the second."""
    await lab.cable_every_pair(TestSessionLocal)
    old = await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    async with _client_as("one") as client:
        exported = await lab.export_file(client, fmt)
        async with TestSessionLocal() as session:
            await session.delete(await session.get(Topology, uuid.UUID(old)))
            await session.commit()
        await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.pair_canvas("led", "led "))
        before = await lab.stored(TestSessionLocal)
        [row] = await lab.import_file(client, exported, fmt, False)
    assert (row["action"], row["reason"]) == ("reject", _taken("Lab"))
    assert await lab.stored(TestSessionLocal) == before


def _without_ids(content: bytes, fmt: str) -> bytes:
    """The file as an older release wrote it."""
    if fmt == "json":
        items = json.loads(content)["items"]
        return json.dumps([{k: v for k, v in i.items() if k != "id"} for i in items]).encode()
    rows = list(csv.reader(io.StringIO(content.decode(), newline="")))
    out = io.StringIO()
    csv.writer(out).writerows(row[:-1] for row in rows)
    return out.getvalue().encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("caller", sorted(lab.CALLERS))
async def test_an_export_of_an_older_release_changes_nothing_stored(caller, fmt):
    """No ids: a name one topology has is matched by it, and the rows of a shared name are
    rejected, in a CSV as one row that holds the lines of both."""
    await lab.cable_every_pair(TestSessionLocal)
    stored = [("Lab", lab.ONE), ("Lab", lab.TWO), ("Lab ", lab.ONE), ("Own", lab.ONE)]
    for n, (name, owner) in enumerate(stored):
        canvas = lab.pair_canvas(*list(itertools.permutations(lab.DEVICES, 2))[n])
        await lab.store(TestSessionLocal, name, owner, canvas)
    before = await lab.stored(TestSessionLocal)
    async with _client_as(caller) as client:
        content = _without_ids(await lab.export_file(client, fmt), fmt)
        rows = await lab.import_file(client, content, fmt, True)
        assert await lab.import_file(client, content, fmt, False) == rows
    assert await lab.stored(TestSessionLocal) == before
    shared = _same_name("Lab") if fmt == "json" else _ambiguous("Lab")
    rest = NOT_OWNED_REASON if caller == "two" else "update"
    assert sorted((r["identity"], r["reason"] or r["action"]) for r in rows) == sorted(
        [("Lab", shared)] * (2 if fmt == "json" else 1) + [("Lab ", rest), ("Own", rest)]
    )


# What a CSV row says of a topology (issue #2382) ----------------------------------------


@pytest.mark.asyncio
async def test_a_csv_whose_lines_were_sorted_changes_nothing():
    await lab.cable_every_pair(TestSessionLocal)
    canvas = copy.deepcopy(lab.CANVASES["lines drawn more than once"])
    await lab.store(TestSessionLocal, "Lab", lab.ONE, canvas)
    before = await lab.stored(TestSessionLocal)
    async with _client_as("one") as client:
        header, *lines = (await lab.export_file(client, "csv")).splitlines(keepends=True)
        assert len(lines) == 3
        turned = b"".join([header, *reversed(lines)])
        [row] = await lab.import_file(client, turned, "csv", False)
    assert row["action"] == "update"
    assert await lab.stored(TestSessionLocal) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lines",
    [
        ["Lab,sw-b,p,sw-a,p,L1"],
        ["Lab,sw-a,p ,sw-b,p,L1"],
        ["Lab,sw-a,p,sw-b,p ,L1"],
        ["Lab,sw-a,,sw-b,p,L1"],
        ["Lab,sw-a,p,sw-b,p,L2"],
        ["Lab,sw-a,p,led,p,L1"],
        ["Lab,sw-a,p,sw-b,p,L1", "Lab,sw-a,p,sw-b,p,L1"],
        ["Lab,sw-a,p,sw-b,p,L1", "Lab,led,,,,"],
        ["Lab,,,,,"],
    ],
    ids=[
        "turned_around",
        "source_port",
        "target_port",
        "no_source_port",
        "layer",
        "device",
        "a_line_more",
        "a_lone_device_more",
        "no_line",
    ],
)
async def test_a_csv_that_says_something_else_rewires_its_topology(lines):
    await lab.cable_every_pair(TestSessionLocal)
    own = await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    header = f"{_CSV_HEADER},topology_id"
    content = "\n".join([header, *(f"{line},{own}" for line in lines)]).encode()
    async with _client_as("one") as client:
        [row] = await lab.import_file(client, content, "csv", False)
    assert row["action"] == "update"
    after = (await lab.stored(TestSessionLocal))[own]
    assert len(after["versions"]) == 2
    edges = [
        [
            next(n for n in after["canvas_data"]["nodes"] if n["id"] == e[end])["data"]["label"]
            for end in ("source", "target")
        ]
        for e in after["canvas_data"]["edges"]
    ]
    assert edges == [
        [cells[1], cells[3]] for cells in (line.split(",") for line in lines) if cells[3]
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("other_id", ["", "3f"], ids=["no_id", "a_broken_id"])
async def test_a_csv_topology_is_never_written_without_its_lines_that_have_no_id(other_id):
    """The id on the first line only, as a spreadsheet may leave it: the topology keeps
    both of its lines, and both rows of the report are rejected."""
    await lab.cable_every_pair(TestSessionLocal)
    canvas = lab.pair_canvas("sw-a", "sw-b")
    canvas["nodes"].append(lab.device_node("n3", "led"))
    canvas["edges"].append(lab.edge("e2", "n2", "n3"))
    own = await lab.store(TestSessionLocal, "Lab", lab.ONE, canvas)
    before = await lab.stored(TestSessionLocal)
    lines = [
        f"{_CSV_HEADER},topology_id",
        f"Lab,sw-a,p,sw-b,p,L1,{own}",
        f"Lab,sw-b,p,led,p,L1,{other_id}",
    ]
    async with _client_as("one") as client:
        for dry_run in (True, False):
            rows = await lab.import_file(client, "\n".join(lines).encode(), "csv", dry_run)
            assert [r["reason"] for r in rows] == [
                _loose_lines("Lab"),
                _NOT_AN_ID if other_id else _same_name("Lab"),
            ]
    assert await lab.stored(TestSessionLocal) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("odd_first", [True, False])
@pytest.mark.parametrize("mistake", ["missing", "invalid", "unknown", "repeated", "mismatch"])
async def test_a_rejected_csv_line_cannot_remove_a_connection(mistake, odd_first):
    """A mistyped id can split one topology into two records. Neither may rewire it."""
    await lab.cable_every_pair(TestSessionLocal)
    canvas = lab.pair_canvas("sw-a", "sw-b")
    canvas["nodes"].append(lab.device_node("n3", "led"))
    canvas["edges"].append(lab.edge("e2", "n2", "n3"))
    own = await lab.store(TestSessionLocal, "Lab", lab.ONE, canvas)
    other = await lab.store(TestSessionLocal, "Other", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    odd, reason = {
        "missing": ("", _same_name("Lab")),
        "invalid": ("xyz", _NOT_AN_ID),
        "unknown": (_UNKNOWN_ID, _taken("Lab")),
        "repeated": (other, _SAME_ID),
        "mismatch": (other, _anothers_name("Other", "Lab")),
    }[mistake]
    lines = [f"Lab,sw-a,p,sw-b,p,L1,{own}", f"Lab,sw-b,p,led,p,L1,{odd}"]
    expected = [
        _loose_lines("Lab") if mistake in ("missing", "invalid") else _REJECTED_LAB_LINES,
        reason,
    ]
    if odd_first:
        lines.reverse()
        expected.reverse()
    if mistake == "repeated":
        lines.insert(1, f"Other,sw-a,p,sw-b,p,L1,{other}")
        expected.insert(1, _SAME_ID)
    content = "\n".join([f"{_CSV_HEADER},topology_id", *lines]).encode()
    before = await lab.stored(TestSessionLocal)
    for dry_run in (True, False):
        with lab.lab_services():
            async with TestSessionLocal() as db:
                report = await import_topologies(
                    db, content, "csv", dry_run, uuid.UUID(lab.ONE["sub"]), lab.ONE["username"]
                )
        assert await lab.stored(TestSessionLocal) == before
        assert report.rejected == report.total == len(expected)
        assert [row.row for row in report.rows] == list(range(len(expected)))
        assert [row.reason for row in report.rows] == expected


@pytest.mark.asyncio
async def test_a_rejected_csv_group_leaves_an_interleaved_topology_its_update():
    """One wrong id affects the exact name only. The report keeps the file's order."""
    await lab.cable_every_pair(TestSessionLocal)
    ids = [
        await lab.store(TestSessionLocal, name, lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
        for name in ("Lab", "Lab ")
    ]
    before = await lab.stored(TestSessionLocal)
    content = _row_file("csv", [(ids[0], "Lab"), (ids[1], "Lab "), (_UNKNOWN_ID, "Lab")])
    async with _client_as("one") as client:
        dry = await lab.import_file(client, content, "csv", True)
        assert await lab.stored(TestSessionLocal) == before
        assert await lab.import_file(client, content, "csv", False) == dry
    assert [(r["identity"], r["action"]) for r in dry] == [
        ("Lab", "reject"),
        ("Lab ", "update"),
        ("Lab", "reject"),
    ]
    after = await lab.stored(TestSessionLocal)
    assert after[ids[0]] == before[ids[0]]
    assert len(after[ids[1]]["versions"]) == len(before[ids[1]]["versions"]) + 1
    assert _device_names(after[ids[1]]["canvas_data"]) == ["led", "led "]


async def _changed_csv_records(sessions):
    """Two changed records sharing a name, in the order of their ids, which is the order
    they are judged in, followed by a separate change."""
    await lab.cable_every_pair(sessions)
    first, second, last = [
        (await lab.store(sessions, name, lab.ONE, lab.pair_canvas("sw-a", "sw-b")), name)
        for name in ("Lab", "Lab", "Next")
    ]
    return [*sorted((first, second)), last]


def _assert_only_next_changed(entries, before, after):
    for tid, _ in entries[:2]:
        assert after[tid] == before[tid]
    last = entries[-1][0]
    assert len(after[last]["versions"]) == 2
    assert _device_names(after[last]["canvas_data"]) == ["led", "led "]


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("unavailable", [True, False], ids=["503", "runtime_error"])
async def test_a_failure_validating_the_second_csv_record_rolls_back_its_group(
    dry_run, unavailable
):
    """Both Lab records would change. A 503 stops the request, a row error lets Next run."""
    from app.services import topology_validation

    entries = await _changed_csv_records(TestSessionLocal)
    before = await lab.stored(TestSessionLocal)
    validate = topology_validation.run_full_topology_validation
    calls = 0

    async def fail_second(canvas, db):
        nonlocal calls
        calls += 1
        if calls == 2:
            if unavailable:
                raise HTTPException(503, detail={"error": "l3_config_unavailable"})
            raise RuntimeError("validation failed")
        return await validate(canvas, db)

    async with _client_as("one") as client:
        with patch.object(topology_validation, "run_full_topology_validation", fail_second):
            response = await _import_csv(
                client, _row_file("csv", entries).decode(), dry_run=dry_run
            )
    after = await lab.stored(TestSessionLocal)
    if unavailable:
        assert response.status_code == 503, response.text
        assert calls == 2
        assert after == before
        return
    assert response.status_code == 200, response.text
    assert calls == 3
    assert [(r["action"], r["reason"]) for r in response.json()["rows"]] == [
        ("reject", _REJECTED_LAB_LINES),
        ("reject", "row could not be imported: RuntimeError"),
        ("update", None),
    ]
    if dry_run:
        assert after == before
    else:
        _assert_only_next_changed(entries, before, after)


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
async def test_a_lost_csv_group_connection_rejects_the_group_and_imports_the_next_name(
    tmp_path, dry_run
):
    """Use a file so losing the connection drops the transaction but leaves the tables."""
    from app.services import topology_validation

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'import.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    validate = topology_validation.run_full_topology_validation
    calls = 0

    async def lose_connection(canvas, db):
        nonlocal calls
        calls += 1
        if calls == 2:
            connection = await db.connection()
            await connection.invalidate()
            raise RuntimeError("lost connection")
        return await validate(canvas, db)

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        entries = await _changed_csv_records(sessions)
        before = await lab.stored(sessions)
        with (
            lab.lab_services(),
            patch.object(topology_validation, "run_full_topology_validation", lose_connection),
        ):
            async with sessions() as db:
                report = await import_topologies(
                    db, _row_file("csv", entries), "csv", dry_run, uuid.UUID(lab.ONE["sub"]), "one"
                )
        after = await lab.stored(sessions)
    finally:
        await engine.dispose()
    assert report.rejected == 2
    assert report.updated == 1
    assert [(r.action, r.reason) for r in report.rows] == [
        ("reject", "row could not be imported: PendingRollbackError"),
        ("reject", "row could not be imported: RuntimeError"),
        ("update", None),
    ]
    if dry_run:
        assert after == before
    else:
        _assert_only_next_changed(entries, before, after)


@pytest.mark.asyncio
async def test_a_failed_csv_group_commit_leaves_both_canvases_and_versions_untouched():
    entries = await _changed_csv_records(TestSessionLocal)
    before = await lab.stored(TestSessionLocal)
    with lab.lab_services():
        async with TestSessionLocal() as db:

            @event.listens_for(db.sync_session, "before_commit", once=True)
            def fail_first_commit(session):
                raise RuntimeError("group commit failed")

            report = await import_topologies(
                db, _row_file("csv", entries), "csv", False, uuid.UUID(lab.ONE["sub"]), "one"
            )
    assert [(r.action, r.reason) for r in report.rows] == [
        ("reject", "row could not be imported: RuntimeError"),
        ("reject", "row could not be imported: RuntimeError"),
        ("update", None),
    ]
    _assert_only_next_changed(entries, before, await lab.stored(TestSessionLocal))


@pytest.mark.asyncio
async def test_a_csv_change_blocked_by_another_owners_lines_can_be_imported_without_them():
    """Both ids are right. The caller can omit the other owner's Lab and retry."""
    await lab.cable_every_pair(TestSessionLocal)
    own = await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    other = await lab.store(TestSessionLocal, "Lab", lab.TWO, lab.pair_canvas("led", "led "))
    before = await lab.stored(TestSessionLocal)
    content = _row_file("csv", [(own, "Lab"), (other, "Lab")])
    async with _client_as("one") as client:
        for dry_run in (True, False):
            rows = await lab.import_file(client, content, "csv", dry_run)
            assert [r["reason"] for r in rows] == [_REJECTED_LAB_LINES, NOT_OWNED_REASON]
            assert await lab.stored(TestSessionLocal) == before
        [row] = await lab.import_file(client, _row_file("csv", [(own, "Lab")]), "csv", False)
        assert row["action"] == "update"
    after = await lab.stored(TestSessionLocal)
    assert after[other] == before[other]
    assert len(after[own]["versions"]) == 2
    assert _device_names(after[own]["canvas_data"]) == ["led", "led "]


@pytest.mark.asyncio
async def test_csv_lines_with_no_name_are_told_so_and_not_that_they_share_one():
    """One line with an id and one with a broken id, neither with a name."""
    await lab.cable_every_pair(TestSessionLocal)
    own = await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    before = await lab.stored(TestSessionLocal)
    async with _client_as("one") as client:
        rows = await lab.import_file(
            client, _row_file("csv", [(own, ""), ("3f", "")]), "csv", False
        )
    assert [r["reason"] for r in rows] == ["missing required field: name", _NOT_AN_ID]
    assert await lab.stored(TestSessionLocal) == before


@pytest.mark.asyncio
async def test_the_lines_of_one_id_are_one_topology_however_it_is_spelled():
    """Upper case, lower case, and spaces around the cell, as a spreadsheet may leave
    them; a line with no name and no id belongs to no topology and is left out."""
    await lab.cable_every_pair(TestSessionLocal)
    canvas = lab.pair_canvas("sw-a", "sw-b")
    canvas["edges"] += [lab.edge("e2", "n1", "n2", ("p ", "p")), lab.edge("e3", "n2", "n1")]
    own = await lab.store(TestSessionLocal, "Lab", lab.ONE, canvas)
    before = await lab.stored(TestSessionLocal)
    lines = [
        f"{_CSV_HEADER},topology_id",
        f"Lab,sw-a,p,sw-b,p,L1,{own}",
        f"Lab,sw-a,p ,sw-b,p,L1,{own.upper()}",
        ",led,p,sw-b,p,L1,",
        f"Lab,sw-b,p,sw-a,p,L1, {own} ",
    ]
    async with _client_as("one") as client:
        rows = await lab.import_file(client, "\n".join(lines).encode(), "csv", False)
    assert rows == [{"row": 0, "action": "update", "identity": "Lab", "reason": None}]
    assert await lab.stored(TestSessionLocal) == before


@pytest.mark.asyncio
async def test_a_csv_device_name_with_a_stray_space_is_unresolved():
    """The cell is the name, so `sw-a ` is never taken for the device `sw-a`."""
    await lab.cable_every_pair(TestSessionLocal)
    async with _client_as("one") as client:
        content = f"{_CSV_HEADER}\nLab,sw-a ,p,sw-b,p,L1\n".encode()
        [row] = await lab.import_file(client, content, "csv", False)
    assert (row["action"], row["reason"]) == ("reject", "unresolved device names: 'sw-a '")
    assert await lab.stored(TestSessionLocal) == {}


@pytest.mark.asyncio
async def test_a_reason_quotes_only_the_names_with_a_blank_at_an_end():
    """In both reasons that list names: the devices not found, and the lines refused."""
    async with _client_as("one") as client:
        content = f"{_CSV_HEADER}\nLab,ghost,p,\u00a0ghost,p,L1\nLab,ghost\t,p,a b,p,L1\n"
        [missing] = await lab.import_file(client, content.encode(), "csv", False)
        content = f"{_CSV_HEADER}\nLab,led ,p,led,p,L1\nLab,led,p,sw-a,p,L1\n"
        [refused] = await lab.import_file(client, content.encode(), "csv", False)
    assert missing["reason"] == "unresolved device names: a b, ghost, 'ghost\\t', '\\xa0ghost'"
    assert refused["reason"] == (
        "topology validation failed: no_port_path('led ' to led), no_port_path(led to sw-a)"
    )
    assert await lab.stored(TestSessionLocal) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_a_device_name_that_another_device_took_points_the_topology_at_it(fmt):
    """A device deleted and registered again under its name: importing the export joins
    the topology to the new one. That is a change, with a version."""
    await lab.cable_every_pair(TestSessionLocal)
    canvas = lab.pair_canvas("sw-a", "sw-b")
    canvas["nodes"][0]["data"]["device"]["id"] = str(uuid.uuid4())
    own = await lab.store(TestSessionLocal, "Lab", lab.ONE, canvas)
    async with _client_as("one") as client:
        exported = await lab.export_file(client, fmt)
        [row] = await lab.import_file(client, exported, fmt, False)
    assert row["action"] == "update"
    after = (await lab.stored(TestSessionLocal))[own]
    assert after["canvas_data"]["nodes"][0]["data"]["device"]["id"] == lab.DEVICES["sw-a"]
    assert len(after["versions"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_a_row_replaces_a_stored_canvas_no_export_could_hold(fmt):
    await lab.cable_every_pair(TestSessionLocal)
    own = await lab.store(TestSessionLocal, "Lab", lab.ONE, {"nodes": ["bad"], "edges": []})
    async with _client_as("one") as client:
        [row] = await lab.import_file(client, _row_file(fmt, [(own, "Lab")]), fmt, False)
    assert (row["action"], row["reason"]) == ("update", None)
    after = (await lab.stored(TestSessionLocal))[own]
    assert _device_names(after["canvas_data"]) == ["led", "led "]


# A row that says nothing of the canvas changes no stored canvas (issue #2443) -------------

NO_CANVAS_REASON = (
    "the row has no canvas, so it does not say what the topology holds; add the canvas, which "
    'an export writes, or write an empty one, {"nodes": [], "edges": []}, to empty the topology'
)
_EMPTY = {"nodes": [], "edges": []}
_NO_CANVAS_ROWS = {
    "absent": {},
    "null": {"canvas": None},
    "under_another_key": {"canvas_data": lab.pair_canvas("led", "sw-b")},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("by", ["id", "name"])
@pytest.mark.parametrize("kind", sorted(_NO_CANVAS_ROWS))
async def test_a_row_with_no_canvas_never_updates_a_topology(kind, by, dry_run):
    """Its row is rejected, whichever way it names the topology, and nothing stored
    changes. The row after it, which has a canvas, is still written, so the import ran."""
    await lab.cable_every_pair(TestSessionLocal)
    own = await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    other = await lab.store(TestSessionLocal, "Other", lab.ONE, lab.pair_canvas("sw-a", "led"))
    before = await lab.stored(TestSessionLocal)
    row = {"name": "Lab", **({"id": own} if by == "id" else {}), **_NO_CANVAS_ROWS[kind]}
    changed = {"id": other, "name": "Other", "canvas": lab.pair_canvas("led", "sw-b")}
    async with _client_as("one") as client:
        rows = await lab.import_file(client, [row, changed], "json", dry_run)
    assert [(r["action"], r["identity"], r["reason"]) for r in rows] == [
        ("reject", "Lab", NO_CANVAS_REASON),
        ("update", "Other", None),
    ]
    after = await lab.stored(TestSessionLocal)
    assert after[own] == before[own]
    assert (after[other] == before[other]) == dry_run


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("fields", [*_NO_CANVAS_ROWS.values(), {"canvas": _EMPTY}])
async def test_a_row_with_no_canvas_still_creates_an_empty_topology(fields, dry_run):
    kept = await lab.store(TestSessionLocal, "Other", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    before = await lab.stored(TestSessionLocal)
    async with _client_as("one") as client:
        [row] = await lab.import_file(client, [{"name": "Lab", **fields}], "json", dry_run)
    assert (row["action"], row["reason"]) == ("create", None)
    after = await lab.stored(TestSessionLocal)
    assert after.pop(kept) == before[kept]
    assert [(t["name"], t["canvas_data"], len(t["versions"])) for t in after.values()] == (
        [] if dry_run else [("Lab", _EMPTY, 1)]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("canvas", [_EMPTY, {}], ids=["empty_lists", "empty_object"])
async def test_an_empty_canvas_that_the_file_writes_out_empties_the_topology(canvas, dry_run):
    own = await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    before = await lab.stored(TestSessionLocal)
    async with _client_as("one") as client:
        item = {"id": own, "name": "Lab", "canvas": canvas}
        [row] = await lab.import_file(client, [item], "json", dry_run)
    assert (row["action"], row["reason"]) == ("update", None)
    after = await lab.stored(TestSessionLocal)
    if dry_run:
        assert after == before
    else:
        assert after[own]["canvas_data"] == _EMPTY
        assert [v["canvas_data"] for v in after[own]["versions"]] == [
            lab.pair_canvas("sw-a", "sw-b"),
            _EMPTY,
        ]


@pytest.mark.asyncio
async def test_a_row_with_no_canvas_for_another_users_topology_is_refused_as_not_theirs():
    """Whose topology it is comes first, as for a row that has a canvas."""
    theirs = await lab.store(TestSessionLocal, "Lab", lab.TWO, lab.pair_canvas("sw-a", "sw-b"))
    async with _client_as("one") as client:
        [row] = await lab.import_file(client, [{"id": theirs, "name": "Lab"}], "json", False)
    assert (row["action"], row["reason"]) == ("reject", NOT_OWNED_REASON)
