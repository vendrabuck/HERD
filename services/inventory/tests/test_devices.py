import io
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.services.device_delete_guard import CablingDependents
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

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
    with (
        patch("app.services.driver_service.upload_object", side_effect=mock_upload_object),
        patch("app.services.driver_service.delete_object", side_effect=mock_delete_object),
    ):
        yield


@pytest.fixture(autouse=True)
def _mock_reservation_guard():
    """Default the issue #391 delete guard to "no blocking reservations".

    Most tests in this file delete devices incidentally and never reach a real
    reservations service; tests that exercise the guard's 409/503 behavior
    directly override this with their own nested patch.
    """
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
                {"key": "interfaces", "label": "Interfaces", "type": "number"},
                {"key": "ha_enabled", "label": "HA Enabled", "type": "boolean"},
                {
                    "key": "vendor",
                    "label": "Vendor",
                    "type": "dropdown",
                    "options": ["Juniper", "Fortinet", "Cisco"],
                },
            ],
        },
        {
            "name": "Location",
            "fields": [
                {"key": "rack", "label": "Rack", "type": "string"},
            ],
        },
    ],
}


_driver_counter = 0


async def _create_driver(client, name_suffix="") -> str:
    global _driver_counter
    _driver_counter += 1
    content = b"PK\x03\x04test"
    drv_resp = await client.post(
        "/drivers",
        data={
            "name": f"Test Driver {_driver_counter}{name_suffix}",
            "connection_type": "Management",
        },
        files={"file": ("driver.zip", io.BytesIO(content), "application/zip")},
    )
    assert drv_resp.status_code == 201
    return drv_resp.json()["id"]


async def _create_template(client, vendor: str = "Juniper Networks", model: str = "EX3300") -> str:
    driver_id = await _create_driver(client)
    payload = {
        **TEMPLATE_PAYLOAD,
        "driver_id": driver_id,
        "vendor": vendor,
        "model": model,
    }
    resp = await client.post("/templates", json=payload)
    assert resp.status_code == 201
    return resp.json()["id"]


async def _create_unknown_identity_template(client) -> str:
    """Create a device template directly via the ORM so it has vendor='unknown'."""
    driver_id = await _create_driver(client)
    from app.models.template import DeviceTemplate

    async with TestSessionLocal() as session:
        tmpl = DeviceTemplate(
            name=f"unknown-{uuid.uuid4()}",
            template_type="device",
            driver_id=uuid.UUID(driver_id),
            exclusive=True,
            icon=None,
            description=None,
            vendor="unknown",
            model="unknown",
            sections=TEMPLATE_PAYLOAD["sections"],
        )
        session.add(tmpl)
        await session.commit()
        await session.refresh(tmpl)
        return str(tmpl.id)


def _device_payload(template_id: str) -> dict:
    return {
        "name": "FW-01",
        "template_id": template_id,
        "topology_type": "PHYSICAL",
        "status": "AVAILABLE",
        "field_data": {
            "model": "EX3300",
            "interfaces": 8,
            "ha_enabled": False,
            "vendor": "Juniper",
            "rack": "A1",
        },
    }


@pytest.mark.asyncio
async def test_create_device(client):
    tid = await _create_template(client)
    resp = await client.post("/devices", json=_device_payload(tid))
    assert resp.status_code == 201
    data = resp.json()
    assert data["name"] == "FW-01"
    assert data["template_id"] == tid
    assert data["template_name"] == "Firewall"
    assert data["template_icon"] == "data:image/png;base64,iVBOR"
    assert data["topology_type"] == "PHYSICAL"
    assert data["field_data"]["model"] == "EX3300"
    assert data["template_vendor"] == "Juniper Networks"
    assert data["template_model"] == "EX3300"
    assert data["template_part_number"] is None


@pytest.mark.asyncio
async def test_device_response_carries_driver_sha256_and_filename(client):
    """The device payload must expose the driver package's sha256 and filename.

    The execution service keys its driver-package cache on driver_sha256; if the
    device payload omits it, the cache key is a constant and never invalidates
    when a driver package is replaced (e.g. one that newly publishes
    config_schema()). Pin both fields on the create, public GET, and internal
    GET (the route execution actually fetches) so the contract cannot regress.
    """
    driver_id = await _create_driver(client)
    # Read the driver package back to learn its computed sha256 / filename.
    drv = (await client.get(f"/drivers/{driver_id}")).json()
    expected_sha = drv["sha256"]
    expected_filename = drv["filename"]

    tmpl_resp = await client.post(
        "/templates",
        json={**TEMPLATE_PAYLOAD, "driver_id": driver_id, "vendor": "V", "model": "M"},
    )
    tid = tmpl_resp.json()["id"]
    create = await client.post("/devices", json=_device_payload(tid))
    assert create.status_code == 201
    body = create.json()
    assert body["driver_sha256"] == expected_sha
    assert body["driver_filename"] == expected_filename

    device_id = body["id"]
    # Public GET.
    got = (await client.get(f"/devices/{device_id}")).json()
    assert got["driver_sha256"] == expected_sha
    assert got["driver_filename"] == expected_filename

    # Internal GET: this is the exact route execution's fetch_device uses, so it
    # is the contract that actually unblocks cache invalidation.
    internal = await client.get(
        f"/devices/{device_id}/internal",
        headers={"X-Internal-Token": "test-token"},
    )
    assert internal.status_code == 200
    assert internal.json()["driver_sha256"] == expected_sha
    assert internal.json()["driver_filename"] == expected_filename


@pytest.mark.asyncio
async def test_list_devices(client):
    tid = await _create_template(client)
    await client.post("/devices", json=_device_payload(tid))
    resp = await client.get("/devices")
    assert resp.status_code == 200
    assert len(resp.json()["items"]) == 1


@pytest.mark.asyncio
async def test_get_device(client):
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    resp = await client.get(f"/devices/{device_id}")
    assert resp.status_code == 200
    assert resp.json()["id"] == device_id
    assert resp.json()["template_name"] == "Firewall"


@pytest.mark.asyncio
async def test_get_device_non_admin_denied_when_not_visible(client):
    """Regression (IDOR): a non-admin must not read a device outside their group
    visibility via GET /devices/{id}; it returns 404, not the device + field_data."""
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]

    # Switch the caller to a non-admin for the read.
    app.dependency_overrides[get_current_user_payload] = override_auth_user
    with patch(
        "app.routers.devices._resolve_visible_device_ids",
        new=AsyncMock(return_value=set()),  # user can see no devices
    ):
        denied = await client.get(f"/devices/{device_id}")
    assert denied.status_code == 404

    # Same user, but now the device is in their visible set: allowed.
    with patch(
        "app.routers.devices._resolve_visible_device_ids",
        new=AsyncMock(return_value={uuid.UUID(device_id)}),
    ):
        allowed = await client.get(f"/devices/{device_id}")
    assert allowed.status_code == 200
    assert allowed.json()["id"] == device_id


@pytest.mark.asyncio
async def test_single_device_read_fails_closed_on_auth_outage(client):
    """When the auth service is down (visibility resolution raises 503), a
    non-admin single-device read returns 503, not the device. Fail closed."""
    from fastapi import HTTPException

    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]

    app.dependency_overrides[get_current_user_payload] = override_auth_user
    with patch(
        "app.routers.devices._resolve_visible_device_ids",
        new=AsyncMock(side_effect=HTTPException(status_code=503, detail="auth down")),
    ):
        resp = await client.get(f"/devices/{device_id}")
    assert resp.status_code == 503


@pytest.mark.asyncio
async def test_device_list_fails_closed_on_auth_outage(client):
    """When the auth service is down, a non-admin device list returns 503
    instead of fail-open showing every device."""
    from fastapi import HTTPException

    tid = await _create_template(client)
    await client.post("/devices", json=_device_payload(tid))

    app.dependency_overrides[get_current_user_payload] = override_auth_user
    with patch(
        "app.routers.devices._resolve_visible_device_ids",
        new=AsyncMock(side_effect=HTTPException(status_code=503, detail="auth down")),
    ):
        resp = await client.get("/devices")
    assert resp.status_code == 503


@pytest.mark.asyncio
async def test_update_device(client):
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    resp = await client.put(f"/devices/{device_id}", json={"status": "OFFLINE"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "OFFLINE"


@pytest.mark.asyncio
async def test_delete_device(client):
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    with patch(
        "app.routers.devices.assert_device_deletable",
        new=AsyncMock(return_value=[]),
    ):
        resp = await client.delete(f"/devices/{device_id}")
    assert resp.status_code == 204
    get_resp = await client.get(f"/devices/{device_id}")
    assert get_resp.status_code == 404


@pytest.fixture
def real_delete_guard():
    """Undo the autouse router-level stub so the real guard helper runs."""
    from app.services.device_delete_guard import assert_device_deletable

    with patch("app.routers.devices.assert_device_deletable", new=assert_device_deletable):
        yield


@pytest.mark.asyncio
async def test_delete_device_blocked_by_active_reservation(client, real_delete_guard):
    """Issue #391 and #900: a device held by a non-terminal reservation refuses
    the delete with a pinned 409 shape naming the blocking reservation ids, and
    the additive transit list is present (empty: no transit-only holder)."""
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    with (
        patch(
            "app.services.device_delete_guard.find_blocking_reservations_for_device",
            new=AsyncMock(
                return_value=[
                    {"id": "r1", "user_id": "u1", "status": "ACTIVE", "end_time": "t"},
                    {"id": "r2", "user_id": "u2", "status": "PENDING", "end_time": "t"},
                ]
            ),
        ),
        patch(
            "app.services.device_delete_guard.find_cabling_dependents_for_device",
            new=AsyncMock(return_value=CablingDependents([], 0, [])),
        ),
    ):
        resp = await client.delete(f"/devices/{device_id}")
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail == {
        "error": "device_in_use",
        "reservation_ids": ["r1", "r2"],
        "transit_reservation_ids": [],
        "transit_reservations": [],
    }
    # The device must still exist: the delete never ran.
    get_resp = await client.get(f"/devices/{device_id}")
    assert get_resp.status_code == 200


@pytest.mark.asyncio
async def test_delete_device_blocked_as_transit_hop_only(client, real_delete_guard):
    """Issue #900: a device in no reservation's booked set but on a live fork's
    wiring is refused, and the reservation is named as a transit holder, by its purpose
    and owner beside its id (issue #2153)."""
    rid = str(uuid.uuid4())
    name = {
        "id": rid,
        "user_id": str(uuid.uuid4()),
        "owner_name": "alice",
        "purpose": "Core soak",
        "device_ids": [],
    }
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    with (
        patch(
            "app.services.device_delete_guard.find_blocking_reservations_for_device",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "app.services.device_delete_guard.find_cabling_dependents_for_device",
            new=AsyncMock(return_value=CablingDependents([rid], 0, [])),
        ),
        patch(
            "herd_common.reservation_names.call_service",
            new=AsyncMock(return_value=httpx.Response(200, json=[name])),
        ),
    ):
        resp = await client.delete(f"/devices/{device_id}")
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "error": "device_in_use",
        "reservation_ids": [rid],
        "transit_reservation_ids": [rid],
        "transit_reservations": [{"id": rid, "purpose": "Core soak", "owner_name": "alice"}],
    }
    get_resp = await client.get(f"/devices/{device_id}")
    assert get_resp.status_code == 200


@pytest.mark.asyncio
async def test_delete_device_blocked_while_cabled(client, real_delete_guard):
    """Issue #940: an unreserved device that cabling still names is refused with
    the pinned device_cabled shape, and the row survives."""
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    with (
        patch(
            "app.services.device_delete_guard.find_blocking_reservations_for_device",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "app.services.device_delete_guard.find_cabling_dependents_for_device",
            new=AsyncMock(return_value=CablingDependents([], 12, ["c1", "c2"])),
        ),
    ):
        resp = await client.delete(f"/devices/{device_id}")
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "error": "device_cabled",
        "connection_count": 12,
        "connection_ids": ["c1", "c2"],
    }
    get_resp = await client.get(f"/devices/{device_id}")
    assert get_resp.status_code == 200


@pytest.mark.asyncio
async def test_delete_device_proceeds_when_no_blocking_reservations(client):
    """The guard is consulted even when it turns up nothing, then delete runs."""
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    with patch(
        "app.routers.devices.assert_device_deletable",
        new=AsyncMock(return_value=None),
    ) as mock_guard:
        resp = await client.delete(f"/devices/{device_id}")
    assert resp.status_code == 204
    assert mock_guard.await_count == 1
    assert mock_guard.await_args.args[0] == uuid.UUID(device_id)


@pytest.mark.asyncio
async def test_delete_device_blocked_by_reservation_upstream_unreachable_503(
    client, real_delete_guard
):
    """A transport error talking to reservations must not silently let the
    delete through; it fails CLOSED with the pinned wording (issue #391), since
    a delete is destructive and rare, unlike the caller-owned-exempt restore guard."""
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    with patch(
        "app.services.device_delete_guard.find_blocking_reservations_for_device",
        new=AsyncMock(
            side_effect=HTTPException(
                status_code=503,
                detail="reservations service unreachable while checking active reservations",
            )
        ),
    ):
        resp = await client.delete(f"/devices/{device_id}")
    assert resp.status_code == 503
    assert resp.json()["detail"] == "Could not verify device is not in use"
    # The device must still exist: the delete never ran.
    get_resp = await client.get(f"/devices/{device_id}")
    assert get_resp.status_code == 200


@pytest.mark.asyncio
async def test_filter_by_topology_type(client):
    tid = await _create_template(client)
    await client.post("/devices", json={**_device_payload(tid), "topology_type": "PHYSICAL"})
    await client.post(
        "/devices",
        json={**_device_payload(tid), "name": "Cloud-FW-01", "topology_type": "CLOUD"},
    )
    resp = await client.get("/devices?topology_type=PHYSICAL")
    assert resp.status_code == 200
    assert all(d["topology_type"] == "PHYSICAL" for d in resp.json()["items"])


@pytest.mark.asyncio
async def test_user_cannot_create_device(user_client, client):
    tid = await _create_template(client)
    app.dependency_overrides[get_current_user_payload] = override_auth_user
    resp = await user_client.post("/devices", json=_device_payload(tid))
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_user_cannot_update_device(client):
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    app.dependency_overrides[get_current_user_payload] = override_auth_user
    resp = await client.put(f"/devices/{device_id}", json={"status": "OFFLINE"})
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_user_cannot_delete_device(client):
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    app.dependency_overrides[get_current_user_payload] = override_auth_user
    resp = await client.delete(f"/devices/{device_id}")
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_user_can_list_devices(user_client):
    # Mock group-visibility resolution so the list path does not reach the
    # (absent) auth service. Visibility resolution failing closed is covered by
    # test_device_list_fails_closed_on_auth_outage.
    with patch(
        "app.routers.devices._resolve_visible_device_ids",
        new=AsyncMock(return_value=set()),
    ):
        resp = await user_client.get("/devices")
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_internal_status_update(client):
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    resp = await client.post(
        f"/devices/{device_id}/status",
        json={"status": "RESERVED"},
        headers={"X-Internal-Token": "test-token"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "RESERVED"


@pytest.mark.asyncio
async def test_internal_status_update_bad_token(client):
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    resp = await client.post(
        f"/devices/{device_id}/status",
        json={"status": "RESERVED"},
        headers={"X-Internal-Token": "wrong-token"},
    )
    assert resp.status_code == 403


# --- fault-injection seam (issue #214) ---


@pytest.mark.asyncio
async def test_fault_injection_fails_sentinel_device(client, monkeypatch):
    """With HERD_FAULT_INJECTION on, a sentinel-named device's status update is
    refused with 503 and the device status is left UNCHANGED (the fault raises
    before set_device_status runs)."""
    monkeypatch.setenv("HERD_FAULT_INJECTION", "1")
    tid = await _create_template(client)
    payload = {**_device_payload(tid), "name": "FW-__herd_fault_status__-01"}
    create_resp = await client.post("/devices", json=payload)
    device_id = create_resp.json()["id"]

    resp = await client.post(
        f"/devices/{device_id}/status",
        json={"status": "RESERVED"},
        headers={"X-Internal-Token": "test-token"},
    )
    assert resp.status_code == 503
    assert resp.json()["detail"] == ("fault injection: simulated inventory status-update failure")

    # The status update never ran: the device is still AVAILABLE.
    get_resp = await client.get(
        f"/devices/{device_id}/internal", headers={"X-Internal-Token": "test-token"}
    )
    assert get_resp.status_code == 200
    assert get_resp.json()["status"] == "AVAILABLE"


@pytest.mark.asyncio
async def test_fault_injection_skips_normal_device(client, monkeypatch):
    """With the env on but a normally-named device, the status update succeeds:
    the sentinel name gate, not the env alone, selects the failing device."""
    monkeypatch.setenv("HERD_FAULT_INJECTION", "1")
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]

    resp = await client.post(
        f"/devices/{device_id}/status",
        json={"status": "RESERVED"},
        headers={"X-Internal-Token": "test-token"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "RESERVED"


@pytest.mark.asyncio
async def test_fault_injection_inert_when_env_unset(client, monkeypatch):
    """With HERD_FAULT_INJECTION unset (default), even a sentinel-named device
    updates normally: the env gate, not just the name, must be tripped."""
    monkeypatch.delenv("HERD_FAULT_INJECTION", raising=False)
    tid = await _create_template(client)
    payload = {**_device_payload(tid), "name": "FW-__herd_fault_status__-02"}
    create_resp = await client.post("/devices", json=payload)
    device_id = create_resp.json()["id"]

    resp = await client.post(
        f"/devices/{device_id}/status",
        json={"status": "RESERVED"},
        headers={"X-Internal-Token": "test-token"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "RESERVED"


# --- 404 tests ---


@pytest.mark.asyncio
async def test_get_device_not_found(client):
    resp = await client.get(f"/devices/{uuid.uuid4()}")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_update_device_not_found(client):
    resp = await client.put(f"/devices/{uuid.uuid4()}", json={"status": "OFFLINE"})
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_delete_device_not_found(client):
    resp = await client.delete(f"/devices/{uuid.uuid4()}")
    assert resp.status_code == 404


# --- Internal status missing token ---


@pytest.mark.asyncio
async def test_internal_status_update_missing_token(client):
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    resp = await client.post(
        f"/devices/{device_id}/status",
        json={"status": "RESERVED"},
    )
    assert resp.status_code == 422


# --- Filter by status ---


@pytest.mark.asyncio
async def test_filter_by_status(client):
    tid = await _create_template(client)
    await client.post("/devices", json=_device_payload(tid))
    create2 = await client.post(
        "/devices", json={**_device_payload(tid), "name": "FW-02", "status": "AVAILABLE"}
    )
    device2_id = create2.json()["id"]
    await client.put(f"/devices/{device2_id}", json={"status": "OFFLINE"})
    resp = await client.get("/devices?status=AVAILABLE")
    assert resp.status_code == 200
    devices = resp.json()["items"]
    assert all(d["status"] == "AVAILABLE" for d in devices)
    assert len(devices) == 1


# --- Filter by template_id ---


@pytest.mark.asyncio
async def test_filter_by_template_id(client):
    tid = await _create_template(client)
    # Create a second driver + template
    content = b"PK\x03\x04test"
    drv2 = await client.post(
        "/drivers",
        data={"name": "Switch Driver", "connection_type": "Management"},
        files={"file": ("driver.zip", io.BytesIO(content), "application/zip")},
    )
    switch_sections = [
        {
            "name": "Info",
            "fields": [
                {"key": "ports", "label": "Ports", "type": "number"},
            ],
        },
    ]
    resp2 = await client.post(
        "/templates",
        json={
            "name": "Switch",
            "driver_id": drv2.json()["id"],
            "vendor": "Generic",
            "model": "Switch",
            "sections": switch_sections,
        },
    )
    tid2 = resp2.json()["id"]

    await client.post("/devices", json=_device_payload(tid))
    await client.post(
        "/devices",
        json={
            "name": "SW-01",
            "template_id": tid2,
            "topology_type": "PHYSICAL",
            "field_data": {"ports": 48},
        },
    )
    resp = await client.get(f"/devices?template_id={tid}")
    assert resp.status_code == 200
    devices = resp.json()["items"]
    assert len(devices) == 1
    assert devices[0]["template_id"] == tid


@pytest.mark.asyncio
async def test_pagination_limit(client):
    tid = await _create_template(client)
    for i in range(3):
        await client.post("/devices", json={**_device_payload(tid), "name": f"FW-{i}"})
    resp = await client.get("/devices?limit=2")
    assert resp.status_code == 200
    assert len(resp.json()["items"]) == 2


@pytest.mark.asyncio
async def test_pagination_skip(client):
    tid = await _create_template(client)
    for i in range(3):
        await client.post("/devices", json={**_device_payload(tid), "name": f"FW-{i}"})
    resp = await client.get("/devices?skip=2")
    assert resp.status_code == 200
    assert len(resp.json()["items"]) == 1


@pytest.mark.asyncio
async def test_combined_filters(client):
    tid = await _create_template(client)
    await client.post("/devices", json=_device_payload(tid))
    await client.post(
        "/devices",
        json={**_device_payload(tid), "name": "Cloud-FW", "topology_type": "CLOUD"},
    )
    resp = await client.get(f"/devices?template_id={tid}&topology_type=PHYSICAL")
    assert resp.status_code == 200
    devices = resp.json()["items"]
    assert len(devices) == 1
    assert devices[0]["topology_type"] == "PHYSICAL"


@pytest.mark.asyncio
async def test_device_full_lifecycle(client):
    """Create, update name, GET (verify update), delete, GET (verify 404)."""
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    assert create_resp.status_code == 201
    device_id = create_resp.json()["id"]
    update_resp = await client.put(f"/devices/{device_id}", json={"name": "FW-RENAMED"})
    assert update_resp.status_code == 200
    assert update_resp.json()["name"] == "FW-RENAMED"
    get_resp = await client.get(f"/devices/{device_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["name"] == "FW-RENAMED"
    del_resp = await client.delete(f"/devices/{device_id}")
    assert del_resp.status_code == 204
    gone_resp = await client.get(f"/devices/{device_id}")
    assert gone_resp.status_code == 404


# --- Field validation tests ---


@pytest.mark.asyncio
async def test_create_device_missing_required_field(client):
    tid = await _create_template(client)
    payload = _device_payload(tid)
    del payload["field_data"]["model"]  # model is required
    resp = await client.post("/devices", json=payload)
    assert resp.status_code == 422
    assert "model" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_create_device_wrong_field_type(client):
    tid = await _create_template(client)
    payload = _device_payload(tid)
    payload["field_data"]["interfaces"] = "not-a-number"
    resp = await client.post("/devices", json=payload)
    assert resp.status_code == 422
    assert "interfaces" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_create_device_invalid_dropdown_value(client):
    tid = await _create_template(client)
    payload = _device_payload(tid)
    payload["field_data"]["vendor"] = "InvalidVendor"
    resp = await client.post("/devices", json=payload)
    assert resp.status_code == 422
    assert "vendor" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_create_device_unknown_field(client):
    tid = await _create_template(client)
    payload = _device_payload(tid)
    payload["field_data"]["nonexistent"] = "value"
    resp = await client.post("/devices", json=payload)
    assert resp.status_code == 422
    assert "nonexistent" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_create_device_invalid_template(client):
    resp = await client.post(
        "/devices",
        json={
            "name": "FW-01",
            "template_id": str(uuid.uuid4()),
            "topology_type": "PHYSICAL",
            "field_data": {},
        },
    )
    assert resp.status_code == 422
    assert "Template not found" in resp.json()["detail"]


# --- Template delete blocked by devices ---


@pytest.mark.asyncio
async def test_delete_template_blocked_by_devices(client):
    tid = await _create_template(client)
    await client.post("/devices", json=_device_payload(tid))
    resp = await client.delete(f"/templates/{tid}")
    assert resp.status_code == 409
    assert "devices still reference" in resp.json()["detail"]


# --- Additional field validation tests ---


@pytest.mark.asyncio
async def test_create_device_with_multiword_dropdown_value(client):
    tid = await _create_template(client)
    payload = _device_payload(tid)
    payload["field_data"]["vendor"] = "Juniper"
    resp = await client.post("/devices", json=payload)
    assert resp.status_code == 201
    assert resp.json()["field_data"]["vendor"] == "Juniper"


@pytest.mark.asyncio
async def test_create_device_optional_fields_omitted(client):
    tid = await _create_template(client)
    payload = {
        "name": "FW-Minimal",
        "template_id": tid,
        "topology_type": "PHYSICAL",
        "field_data": {
            "model": "EX3300",
        },
    }
    resp = await client.post("/devices", json=payload)
    assert resp.status_code == 201
    assert resp.json()["field_data"]["model"] == "EX3300"


@pytest.mark.asyncio
async def test_create_device_empty_field_data_no_required(client):
    """Template with no required fields; empty field_data should succeed."""
    driver_id = await _create_driver(client)
    template_payload = {
        "name": "Simple Template",
        "driver_id": driver_id,
        "vendor": "V",
        "model": "M",
        "sections": [
            {
                "name": "Info",
                "fields": [
                    {"key": "notes", "label": "Notes", "type": "string"},
                ],
            }
        ],
    }
    resp = await client.post("/templates", json=template_payload)
    tid = resp.json()["id"]
    device_resp = await client.post(
        "/devices",
        json={
            "name": "DEV-01",
            "template_id": tid,
            "topology_type": "PHYSICAL",
            "field_data": {},
        },
    )
    assert device_resp.status_code == 201


@pytest.mark.asyncio
async def test_create_device_empty_field_data_with_required(client):
    """Template with required fields; empty field_data should fail."""
    tid = await _create_template(client)
    resp = await client.post(
        "/devices",
        json={
            "name": "FW-Bad",
            "template_id": tid,
            "topology_type": "PHYSICAL",
            "field_data": {},
        },
    )
    assert resp.status_code == 422
    assert "model" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_update_device_field_data(client):
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    new_field_data = {
        "model": "EX4400",
        "interfaces": 16,
        "ha_enabled": True,
        "vendor": "Juniper",
        "rack": "B2",
    }
    resp = await client.put(f"/devices/{device_id}", json={"field_data": new_field_data})
    assert resp.status_code == 200
    assert resp.json()["field_data"]["model"] == "EX4400"
    assert resp.json()["field_data"]["interfaces"] == 16


@pytest.mark.asyncio
async def test_update_device_invalid_field_data(client):
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    resp = await client.put(
        f"/devices/{device_id}",
        json={"field_data": {"model": "EX4400", "vendor": "InvalidVendor"}},
    )
    assert resp.status_code == 422
    assert "vendor" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_create_device_boolean_field(client):
    tid = await _create_template(client)
    for val in [True, False]:
        payload = _device_payload(tid)
        payload["name"] = f"FW-bool-{val}"
        payload["field_data"]["ha_enabled"] = val
        resp = await client.post("/devices", json=payload)
        assert resp.status_code == 201
        assert resp.json()["field_data"]["ha_enabled"] is val


@pytest.mark.asyncio
async def test_create_device_number_field_float(client):
    tid = await _create_template(client)
    payload = _device_payload(tid)
    payload["field_data"]["interfaces"] = 8.5
    resp = await client.post("/devices", json=payload)
    assert resp.status_code == 201
    assert resp.json()["field_data"]["interfaces"] == 8.5


@pytest.mark.asyncio
async def test_create_device_with_port_template_fails(client):
    """Using a port template to create a device should fail."""
    port_template = {
        "name": "GigE Port",
        "template_type": "port",
        "sections": [
            {
                "name": "Config",
                "fields": [
                    {"key": "speed", "label": "Speed", "type": "string"},
                ],
            }
        ],
    }
    resp = await client.post("/templates", json=port_template)
    assert resp.status_code == 201
    pt_id = resp.json()["id"]
    resp = await client.post(
        "/devices",
        json={
            "name": "Bad Device",
            "template_id": pt_id,
            "topology_type": "PHYSICAL",
            "field_data": {},
        },
    )
    assert resp.status_code == 422
    assert "not a device template" in resp.json()["detail"]


# --- No-auth and pagination tests ---


@pytest.fixture
async def no_auth_client():
    """Client with DB override but no auth override, so real JWT validation runs."""
    app.dependency_overrides[get_db] = override_get_db
    # Do NOT override get_current_user_payload
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_list_devices_invalid_token(no_auth_client):
    """Request with invalid Bearer token returns 401."""
    resp = await no_auth_client.get("/devices", headers={"Authorization": "Bearer garbage"})
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_pagination_skip_and_limit_combined(client):
    """Create 5 devices, skip=1 limit=2 returns exactly 2."""
    tid = await _create_template(client)
    for i in range(5):
        await client.post("/devices", json={**_device_payload(tid), "name": f"FW-{i}"})
    resp = await client.get("/devices?skip=1&limit=2")
    assert resp.status_code == 200
    assert len(resp.json()["items"]) == 2


# --- Duplicate name tests ---


@pytest.mark.asyncio
async def test_create_device_duplicate_name(client):
    """Creating two devices with the same name returns 409."""
    tid = await _create_template(client)
    resp1 = await client.post("/devices", json=_device_payload(tid))
    assert resp1.status_code == 201
    resp2 = await client.post("/devices", json=_device_payload(tid))
    assert resp2.status_code == 409
    assert resp2.json()["detail"] == "Device with name 'FW-01' already exists"


@pytest.mark.asyncio
async def test_update_device_duplicate_name(client):
    """Updating a device name to match an existing device returns 409."""
    tid = await _create_template(client)
    await client.post("/devices", json=_device_payload(tid))
    resp2 = await client.post("/devices", json={**_device_payload(tid), "name": "FW-02"})
    assert resp2.status_code == 201
    device2_id = resp2.json()["id"]
    resp = await client.put(f"/devices/{device2_id}", json={"name": "FW-01"})
    assert resp.status_code == 409
    assert "already exists" in resp.json()["detail"]


# --- Default value tests ---


@pytest.mark.asyncio
async def test_create_device_with_default_applied(client):
    """Field with default; field_data omits it; verify default is auto-filled."""
    driver_id = await _create_driver(client)
    template_payload = {
        "name": "DefaultTemplate",
        "driver_id": driver_id,
        "vendor": "V",
        "model": "M",
        "sections": [
            {
                "name": "Info",
                "fields": [
                    {
                        "key": "region",
                        "label": "Region",
                        "type": "string",
                        "required": True,
                        "default": "us-west-1",
                    },
                ],
            }
        ],
    }
    resp = await client.post("/templates", json=template_payload)
    assert resp.status_code == 201
    tid = resp.json()["id"]
    device_resp = await client.post(
        "/devices",
        json={
            "name": "DEV-Default",
            "template_id": tid,
            "topology_type": "PHYSICAL",
            "field_data": {},
        },
    )
    assert device_resp.status_code == 201
    assert device_resp.json()["field_data"]["region"] == "us-west-1"


# Every own property name of JavaScript's Object.prototype (issue #1772): the
# names a template field key can share with a member every object inherits in
# the browser. Each fits the field key character set (INV-TPL-5).
INHERITED_OBJECT_MEMBER_NAMES = [
    "constructor",
    "__defineGetter__",
    "__defineSetter__",
    "hasOwnProperty",
    "__lookupGetter__",
    "__lookupSetter__",
    "isPrototypeOf",
    "propertyIsEnumerable",
    "toString",
    "valueOf",
    "__proto__",
    "toLocaleString",
]


@pytest.mark.asyncio
async def test_field_keys_named_like_inherited_object_members_are_ordinary_keys(client):
    """A template may key its fields with any of these names, and a device stores,
    returns, and omits values under them like any other key."""
    driver_id = await _create_driver(client)
    resp = await client.post(
        "/templates",
        json={
            "name": "MemberKeys",
            "driver_id": driver_id,
            "vendor": "V",
            "model": "M",
            "sections": [
                {
                    "name": "Members",
                    "fields": [
                        {"key": name, "label": f"Field {name}", "type": "string"}
                        for name in INHERITED_OBJECT_MEMBER_NAMES
                    ],
                }
            ],
        },
    )
    assert resp.status_code == 201
    tid = resp.json()["id"]
    keys = [f["key"] for f in resp.json()["sections"][0]["fields"]]
    assert keys == INHERITED_OBJECT_MEMBER_NAMES

    values = {name: f"v-{name}" for name in INHERITED_OBJECT_MEMBER_NAMES}
    filled = await client.post(
        "/devices",
        json={
            "name": "DEV-Members",
            "template_id": tid,
            "topology_type": "PHYSICAL",
            "field_data": values,
        },
    )
    assert filled.status_code == 201
    got = await client.get(f"/devices/{filled.json()['id']}")
    assert got.status_code == 200
    assert got.json()["field_data"] == values

    empty = await client.post(
        "/devices",
        json={
            "name": "DEV-Members-Empty",
            "template_id": tid,
            "topology_type": "PHYSICAL",
            "field_data": {},
        },
    )
    assert empty.status_code == 201
    assert empty.json()["field_data"] == {}


@pytest.mark.asyncio
async def test_default_not_overridden(client):
    """Field with default; field_data provides a value; verify user value wins."""
    driver_id = await _create_driver(client)
    template_payload = {
        "name": "DefaultTemplate2",
        "driver_id": driver_id,
        "vendor": "V",
        "model": "M",
        "sections": [
            {
                "name": "Info",
                "fields": [
                    {
                        "key": "region",
                        "label": "Region",
                        "type": "string",
                        "required": True,
                        "default": "us-west-1",
                    },
                ],
            }
        ],
    }
    resp = await client.post("/templates", json=template_payload)
    assert resp.status_code == 201
    tid = resp.json()["id"]
    device_resp = await client.post(
        "/devices",
        json={
            "name": "DEV-Override",
            "template_id": tid,
            "topology_type": "PHYSICAL",
            "field_data": {"region": "eu-central-1"},
        },
    )
    assert device_resp.status_code == 201
    assert device_resp.json()["field_data"]["region"] == "eu-central-1"


async def _post_template_with_one_field(client, field: dict):
    """POST a device template that is valid in every other respect (driver, vendor,
    model), so the field's own rule is the only one that can refuse it."""
    driver_id = await _create_driver(client)
    return await client.post(
        "/templates",
        json={
            "name": "OneField",
            "driver_id": driver_id,
            "vendor": "V",
            "model": "M",
            "sections": [{"name": "Info", "fields": [field]}],
        },
    )


@pytest.mark.asyncio
async def test_template_default_type_mismatch(client):
    """INV-TPL-8: a number field whose default is a string is refused, and the one
    error item points at that field."""
    resp = await _post_template_with_one_field(
        client,
        {"key": "count", "label": "Count", "type": "number", "default": "not-a-number"},
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == [
        {
            "type": "value_error",
            "loc": ["body", "sections", 0, "fields", 0],
            "msg": "Value error, Default for number field must be a number",
        }
    ]
    # The same field with a number default is accepted.
    ok = await _post_template_with_one_field(
        client, {"key": "count", "label": "Count", "type": "number", "default": 3}
    )
    assert ok.status_code == 201, ok.text


@pytest.mark.asyncio
async def test_template_dropdown_default_not_in_options(client):
    """INV-TPL-8: a dropdown default outside its options is refused, and the one error
    item points at that field."""
    resp = await _post_template_with_one_field(
        client,
        {
            "key": "color",
            "label": "Color",
            "type": "dropdown",
            "options": ["red", "blue"],
            "default": "green",
        },
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == [
        {
            "type": "value_error",
            "loc": ["body", "sections", 0, "fields", 0],
            "msg": "Value error, Default 'green' is not in options: 'red', 'blue'",
        }
    ]


@pytest.mark.asyncio
async def test_template_dropdown_default_valid(client):
    """Dropdown default in options returns 201."""
    driver_id = await _create_driver(client)
    template_payload = {
        "name": "GoodDropdown",
        "driver_id": driver_id,
        "vendor": "V",
        "model": "M",
        "sections": [
            {
                "name": "Info",
                "fields": [
                    {
                        "key": "color",
                        "label": "Color",
                        "type": "dropdown",
                        "options": ["red", "blue", "green"],
                        "default": "blue",
                    },
                ],
            }
        ],
    }
    resp = await client.post("/templates", json=template_payload)
    assert resp.status_code == 201
    assert resp.json()["sections"][0]["fields"][0]["default"] == "blue"


# --- Exclusive flag on device response ---


@pytest.mark.asyncio
async def test_internal_status_update_nonexistent_device(client):
    """Valid token, bad device ID returns 404."""
    fake_id = str(uuid.uuid4())
    resp = await client.post(
        f"/devices/{fake_id}/status",
        json={"status": "RESERVED"},
        headers={"X-Internal-Token": "test-token"},
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_internal_status_update_to_available(client):
    """Set status to AVAILABLE."""
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    # First set to RESERVED
    await client.post(
        f"/devices/{device_id}/status",
        json={"status": "RESERVED"},
        headers={"X-Internal-Token": "test-token"},
    )
    # Then back to AVAILABLE
    resp = await client.post(
        f"/devices/{device_id}/status",
        json={"status": "AVAILABLE"},
        headers={"X-Internal-Token": "test-token"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "AVAILABLE"


@pytest.mark.asyncio
async def test_internal_status_update_to_maintenance(client):
    """Set status to MAINTENANCE."""
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    resp = await client.post(
        f"/devices/{device_id}/status",
        json={"status": "MAINTENANCE"},
        headers={"X-Internal-Token": "test-token"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "MAINTENANCE"


@pytest.mark.asyncio
async def test_pagination_skip_exceeds_total(client):
    """skip=10 on 3 devices returns []."""
    tid = await _create_template(client)
    for i in range(3):
        await client.post("/devices", json={**_device_payload(tid), "name": f"FW-skip-{i}"})
    resp = await client.get("/devices?skip=10")
    assert resp.status_code == 200
    assert resp.json()["items"] == []


@pytest.fixture
async def superadmin_client():
    def override_auth_superadmin():
        return {
            "sub": "00000000-0000-0000-0000-000000000003",
            "username": "testsuperadmin",
            "role": "superadmin",
        }

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = override_auth_superadmin
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_superadmin_can_create_device(superadmin_client):
    """Superadmin write access works."""
    driver_id = await _create_driver(superadmin_client)
    resp = await superadmin_client.post(
        "/templates",
        json={**TEMPLATE_PAYLOAD, "driver_id": driver_id, "vendor": "V", "model": "M"},
    )
    assert resp.status_code == 201
    tid = resp.json()["id"]
    resp = await superadmin_client.post("/devices", json=_device_payload(tid))
    assert resp.status_code == 201
    assert resp.json()["name"] == "FW-01"


@pytest.mark.asyncio
async def test_list_devices_empty(client):
    """No devices returns 200 + []."""
    resp = await client.get("/devices")
    assert resp.status_code == 200
    assert resp.json()["items"] == []


@pytest.mark.asyncio
async def test_update_device_name_to_same_name(client):
    """Rename to current name succeeds (no self-conflict)."""
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    resp = await client.put(f"/devices/{device_id}", json={"name": "FW-01"})
    assert resp.status_code == 200
    assert resp.json()["name"] == "FW-01"


@pytest.mark.asyncio
async def test_device_response_includes_exclusive(client):
    """Create device with non-exclusive template; verify exclusive: false in GET response."""
    driver_id = await _create_driver(client)
    template_payload = {
        "name": "Shared Router",
        "driver_id": driver_id,
        "vendor": "V",
        "model": "M",
        "exclusive": False,
        "sections": [
            {
                "name": "Info",
                "fields": [
                    {"key": "model", "label": "Model", "type": "string"},
                ],
            }
        ],
    }
    resp = await client.post("/templates", json=template_payload)
    assert resp.status_code == 201
    tid = resp.json()["id"]
    device_resp = await client.post(
        "/devices",
        json={
            "name": "RTR-01",
            "template_id": tid,
            "topology_type": "PHYSICAL",
            "field_data": {},
        },
    )
    assert device_resp.status_code == 201
    assert device_resp.json()["exclusive"] is False
    # Also verify via GET
    device_id = device_resp.json()["id"]
    get_resp = await client.get(f"/devices/{device_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["exclusive"] is False


@pytest.mark.asyncio
async def test_search_devices_by_name(client):
    tid = await _create_template(client)
    await client.post("/devices", json={**_device_payload(tid), "name": "Alpha-FW-01"})
    await client.post("/devices", json={**_device_payload(tid), "name": "Alpha-FW-02"})
    await client.post("/devices", json={**_device_payload(tid), "name": "Bravo-SW-01"})

    resp = await client.get("/devices", params={"search": "Alpha"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 2
    names = [d["name"] for d in data["items"]]
    assert "Alpha-FW-01" in names
    assert "Alpha-FW-02" in names
    assert "Bravo-SW-01" not in names


@pytest.mark.asyncio
async def test_search_devices_no_match(client):
    tid = await _create_template(client)
    await client.post("/devices", json={**_device_payload(tid), "name": "Alpha-FW-01"})

    resp = await client.get("/devices", params={"search": "nonexistent"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 0
    assert data["items"] == []


# Names that differ only in the one character a LIKE pattern could read as something
# else: its two wildcards, the backslash (Postgres's default escape character), and the
# slash (the escape character SQLAlchemy's autoescape names).
_LITERAL_NAMES = ["T_x", "T%x", "T\\x", "T/x", "T-x", "T x", "other"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "search, expected",
    [
        ("T_x", ["T_x"]),
        ("T%x", ["T%x"]),
        ("T\\x", ["T\\x"]),
        ("  T_x \t", ["T_x"]),
        ("   ", _LITERAL_NAMES),
        ("T/x", ["T/x"]),
        ("_", ["T_x"]),
        ("%", ["T%x"]),
        ("T\\", ["T\\x"]),
        ("t_X", ["T_x"]),
        (" T x ", ["T x"]),
        ("T  x", []),
        ("T__x", []),
        ("", _LITERAL_NAMES),
    ],
    ids=[
        "underscore",
        "percent",
        "backslash",
        "outer-spaces",
        "spaces-alone",
        "slash",
        "underscore-alone",
        "percent-alone",
        "backslash-last",
        "case",
        "inner-space",
        "two-inner-spaces",
        "two-underscores",
        "empty",
    ],
)
async def test_the_search_is_trimmed_and_every_character_is_literal(client, search, expected):
    """issue #2291: `_` and `%` matched as wildcards, a space at either end was part of
    the search, and spaces alone listed nothing. The total is counted over the rows the
    search keeps, so a page smaller than the answer still tells the right one."""
    tid = await _create_template(client)
    for name in _LITERAL_NAMES:
        resp = await client.post("/devices", json={**_device_payload(tid), "name": name})
        assert resp.status_code == 201, resp.text

    resp = await client.get("/devices", params={"search": search})
    assert resp.status_code == 200, resp.text
    assert sorted(d["name"] for d in resp.json()["items"]) == sorted(expected)
    assert resp.json()["total"] == len(expected)

    page = (await client.get("/devices", params={"search": search, "limit": 1})).json()
    assert (page["total"], len(page["items"])) == (len(expected), min(1, len(expected)))


# --- Health endpoint ---


@pytest.mark.asyncio
async def test_health_endpoint(client):
    """GET /health returns 200 with service info."""
    resp = await client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["service"] == "inventory"


# --- dut_only filter ---


@pytest.mark.asyncio
async def test_list_devices_dut_only_filter(client):
    """dut_only=true filters out infrastructure devices."""
    # Create management (DUT) driver + template + device
    dut_driver_id = await _create_driver(client, name_suffix="-dut")
    resp = await client.post(
        "/templates",
        json={
            **TEMPLATE_PAYLOAD,
            "name": "DUT Template",
            "driver_id": dut_driver_id,
            "vendor": "V",
            "model": "M",
        },
    )
    assert resp.status_code == 201
    dut_tid = resp.json()["id"]
    await client.post(
        "/devices",
        json={
            "name": "DUT-Device",
            "template_id": dut_tid,
            "topology_type": "PHYSICAL",
            "field_data": {"model": "EX3300"},
        },
    )

    # Create infrastructure driver + template + device
    content = b"PK\x03\x04test"
    infra_drv = await client.post(
        "/drivers",
        data={"name": "Infra Driver DUT Test", "connection_type": "Layer 1 Switch"},
        files={"file": ("driver.zip", io.BytesIO(content), "application/zip")},
    )
    assert infra_drv.status_code == 201
    infra_driver_id = infra_drv.json()["id"]
    resp = await client.post(
        "/templates",
        json={
            **TEMPLATE_PAYLOAD,
            "name": "Infra Template",
            "driver_id": infra_driver_id,
            "vendor": "V",
            "model": "M",
        },
    )
    assert resp.status_code == 201
    infra_tid = resp.json()["id"]
    await client.post(
        "/devices",
        json={
            "name": "Infra-Device",
            "template_id": infra_tid,
            "topology_type": "PHYSICAL",
            "field_data": {"model": "L1-256"},
        },
    )

    # Without dut_only: both devices
    resp_all = await client.get("/devices")
    assert resp_all.status_code == 200
    all_names = [d["name"] for d in resp_all.json()["items"]]
    assert "DUT-Device" in all_names
    assert "Infra-Device" in all_names

    # With dut_only=true: only DUT
    resp_dut = await client.get("/devices", params={"dut_only": "true"})
    assert resp_dut.status_code == 200
    dut_names = [d["name"] for d in resp_dut.json()["items"]]
    assert "DUT-Device" in dut_names
    assert "Infra-Device" not in dut_names


@pytest.mark.asyncio
async def test_list_devices_search_empty(client):
    """Search with no matching results returns empty list and total 0."""
    tid = await _create_template(client)
    await client.post("/devices", json={**_device_payload(tid), "name": "Device-One"})

    resp = await client.get("/devices", params={"search": "zzz-no-match"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["items"] == []
    assert data["total"] == 0


# --- Internal device endpoint ---


@pytest.mark.asyncio
async def test_internal_get_device(client):
    """GET /devices/{id}/internal with valid token returns device."""
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    resp = await client.get(
        f"/devices/{device_id}/internal",
        headers={"X-Internal-Token": "test-token"},
    )
    assert resp.status_code == 200
    assert resp.json()["id"] == device_id


@pytest.mark.asyncio
async def test_internal_get_device_bad_token(client):
    """GET /devices/{id}/internal with bad token returns 403."""
    tid = await _create_template(client)
    create_resp = await client.post("/devices", json=_device_payload(tid))
    device_id = create_resp.json()["id"]
    resp = await client.get(
        f"/devices/{device_id}/internal",
        headers={"X-Internal-Token": "wrong-token"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_internal_get_device_not_found(client):
    """GET /devices/{id}/internal with valid token but nonexistent device returns 404."""
    resp = await client.get(
        f"/devices/{uuid.uuid4()}/internal",
        headers={"X-Internal-Token": "test-token"},
    )
    assert resp.status_code == 404


# --- Template identity guard on device-create ---


@pytest.mark.asyncio
async def test_create_device_blocked_when_template_vendor_unknown(client):
    """Device-create rejects 422 when the template has vendor='unknown'."""
    tid = await _create_unknown_identity_template(client)
    resp = await client.post("/devices", json=_device_payload(tid))
    assert resp.status_code == 422
    assert "unknown hardware identity" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_create_device_succeeds_when_template_identity_known(client):
    """Device-create returns 201 when the template has a known vendor and model."""
    tid = await _create_template(client, vendor="Cisco", model="Catalyst 9300")
    resp = await client.post("/devices", json=_device_payload(tid))
    assert resp.status_code == 201
    data = resp.json()
    assert data["template_vendor"] == "Cisco"
    assert data["template_model"] == "Catalyst 9300"


# --- Password-typed field_data redaction on non-admin reads (issue #247) ---

_PW_TEMPLATE_SECTIONS = [
    {
        "name": "Management",
        "fields": [
            {"key": "ip", "label": "IP", "type": "string"},
            {"key": "login", "label": "Login", "type": "string"},
            {"key": "password", "label": "Password", "type": "password"},
            {"key": "enable_secret", "label": "Enable Secret", "type": "password"},
        ],
    }
]


async def _create_password_template(client) -> str:
    driver_id = await _create_driver(client)
    payload = {
        "name": f"pw-tmpl-{uuid.uuid4()}",
        "template_type": "device",
        "driver_id": driver_id,
        "vendor": "Cisco",
        "model": "Catalyst 9300",
        "sections": _PW_TEMPLATE_SECTIONS,
    }
    resp = await client.post("/templates", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _password_device_payload(template_id: str) -> dict:
    return {
        "name": f"pw-dev-{uuid.uuid4()}",
        "template_id": template_id,
        "topology_type": "PHYSICAL",
        "status": "AVAILABLE",
        "field_data": {
            "ip": "10.0.0.1",
            "login": "admin",
            "password": "s3cr3t-pw",
            "enable_secret": "en@ble",
        },
    }


@pytest.mark.asyncio
async def test_non_admin_get_device_masks_password_fields(client):
    """A non-admin single-device read masks password-typed values, not the keys."""
    tid = await _create_password_template(client)
    created = await client.post("/devices", json=_password_device_payload(tid))
    assert created.status_code == 201
    device_id = created.json()["id"]

    app.dependency_overrides[get_current_user_payload] = override_auth_user
    with patch(
        "app.routers.devices._resolve_visible_device_ids",
        new=AsyncMock(return_value={uuid.UUID(device_id)}),
    ):
        resp = await client.get(f"/devices/{device_id}")
    assert resp.status_code == 200
    fd = resp.json()["field_data"]
    # Password-typed values are masked; the keys survive so the shape is stable.
    assert fd["password"] == "********"
    assert fd["enable_secret"] == "********"
    assert "password" in fd and "enable_secret" in fd
    # Non-password fields pass through unchanged.
    assert fd["ip"] == "10.0.0.1"
    assert fd["login"] == "admin"


@pytest.mark.asyncio
async def test_non_admin_list_devices_masks_password_fields(client):
    """The list endpoint masks password-typed values across returned devices."""
    tid = await _create_password_template(client)
    d1 = (await client.post("/devices", json=_password_device_payload(tid))).json()
    d2 = (await client.post("/devices", json=_password_device_payload(tid))).json()

    app.dependency_overrides[get_current_user_payload] = override_auth_user
    with patch(
        "app.routers.devices._resolve_visible_device_ids",
        new=AsyncMock(return_value={uuid.UUID(d1["id"]), uuid.UUID(d2["id"])}),
    ):
        resp = await client.get("/devices")
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) >= 2
    for item in items:
        fd = item["field_data"]
        assert fd["password"] == "********"
        assert fd["enable_secret"] == "********"
        assert fd["login"] == "admin"


@pytest.mark.asyncio
async def test_admin_get_device_returns_password_fields_unmasked(client):
    """Admins retain the real password values: the device-edit form pre-fills
    field_data, so masking for admins would overwrite secrets with the sentinel
    on save. Admin-gated exposure matches the bulk-export policy."""
    tid = await _create_password_template(client)
    created = await client.post("/devices", json=_password_device_payload(tid))
    device_id = created.json()["id"]

    resp = await client.get(f"/devices/{device_id}")
    assert resp.status_code == 200
    fd = resp.json()["field_data"]
    assert fd["password"] == "s3cr3t-pw"
    assert fd["enable_secret"] == "en@ble"


@pytest.mark.asyncio
async def test_internal_get_device_returns_password_fields_unmasked(client):
    """The internal-token endpoint returns real password values; the execution
    service depends on them to provision devices."""
    tid = await _create_password_template(client)
    created = await client.post("/devices", json=_password_device_payload(tid))
    device_id = created.json()["id"]

    resp = await client.get(
        f"/devices/{device_id}/internal",
        headers={"X-Internal-Token": "test-token"},
    )
    assert resp.status_code == 200
    fd = resp.json()["field_data"]
    assert fd["password"] == "s3cr3t-pw"
    assert fd["enable_secret"] == "en@ble"


# --- POST /devices/batch (issue #250) ---


@pytest.mark.asyncio
async def test_batch_admin_gets_all_requested_and_unknown_ids_omitted(client):
    """Admin batch fetch returns every existing requested device; ids with no
    device row are silently omitted, never a 404 for the whole batch."""
    tid = await _create_template(client)
    d1 = (await client.post("/devices", json=_device_payload(tid))).json()
    d2 = (await client.post("/devices", json={**_device_payload(tid), "name": "FW-02"})).json()
    unknown = str(uuid.uuid4())

    resp = await client.post("/devices/batch", json={"device_ids": [d1["id"], d2["id"], unknown]})
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert {i["id"] for i in items} == {d1["id"], d2["id"]}
    # Full DeviceResponse payloads travel, same shape as the single GET.
    by_id = {i["id"]: i for i in items}
    assert by_id[d1["id"]]["name"] == "FW-01"
    assert by_id[d1["id"]]["template_name"] == "Firewall"


@pytest.mark.asyncio
async def test_batch_empty_list_returns_empty_items(client):
    resp = await client.post("/devices/batch", json={"device_ids": []})
    assert resp.status_code == 200
    assert resp.json() == {"items": []}


@pytest.mark.asyncio
async def test_batch_over_cap_returns_422(client):
    ids = [str(uuid.uuid4()) for _ in range(501)]
    resp = await client.post("/devices/batch", json={"device_ids": ids})
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_batch_at_cap_accepted(client):
    """Exactly 500 ids is within the cap (boundary pin for the 422 threshold)."""
    ids = [str(uuid.uuid4()) for _ in range(500)]
    resp = await client.post("/devices/batch", json={"device_ids": ids})
    assert resp.status_code == 200
    assert resp.json()["items"] == []


@pytest.mark.asyncio
async def test_batch_dedupes_repeated_ids(client):
    tid = await _create_template(client)
    d1 = (await client.post("/devices", json=_device_payload(tid))).json()

    resp = await client.post("/devices/batch", json={"device_ids": [d1["id"], d1["id"], d1["id"]]})
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == d1["id"]


@pytest.mark.asyncio
async def test_batch_non_admin_gets_only_visible_with_passwords_redacted(client):
    """A non-admin batch returns only devices in their visibility set, the
    invisible id is omitted (not 403/404), and password-typed field values are
    masked while non-password fields pass through."""
    tid = await _create_password_template(client)
    visible = (await client.post("/devices", json=_password_device_payload(tid))).json()
    hidden = (await client.post("/devices", json=_password_device_payload(tid))).json()

    app.dependency_overrides[get_current_user_payload] = override_auth_user
    with patch(
        "app.routers.devices._resolve_visible_device_ids",
        new=AsyncMock(return_value={uuid.UUID(visible["id"])}),
    ):
        resp = await client.post(
            "/devices/batch", json={"device_ids": [visible["id"], hidden["id"]]}
        )
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert [i["id"] for i in items] == [visible["id"]]
    fd = items[0]["field_data"]
    assert fd["password"] == "********"
    assert fd["enable_secret"] == "********"
    assert fd["ip"] == "10.0.0.1"
    assert fd["login"] == "admin"


@pytest.mark.asyncio
async def test_batch_non_admin_with_no_visible_ids_returns_empty(client):
    tid = await _create_template(client)
    d1 = (await client.post("/devices", json=_device_payload(tid))).json()

    app.dependency_overrides[get_current_user_payload] = override_auth_user
    with patch(
        "app.routers.devices._resolve_visible_device_ids",
        new=AsyncMock(return_value=set()),
    ):
        resp = await client.post("/devices/batch", json={"device_ids": [d1["id"]]})
    assert resp.status_code == 200
    assert resp.json() == {"items": []}


@pytest.mark.asyncio
async def test_batch_fails_closed_on_auth_outage(client):
    """Auth service down during visibility resolution: 503 propagates, the
    batch never falls open to returning every requested device."""
    from fastapi import HTTPException

    tid = await _create_template(client)
    d1 = (await client.post("/devices", json=_device_payload(tid))).json()

    app.dependency_overrides[get_current_user_payload] = override_auth_user
    with patch(
        "app.routers.devices._resolve_visible_device_ids",
        new=AsyncMock(side_effect=HTTPException(status_code=503, detail="auth down")),
    ):
        resp = await client.post("/devices/batch", json={"device_ids": [d1["id"]]})
    assert resp.status_code == 503


@pytest.mark.asyncio
async def test_batch_malformed_token_subject_returns_401(client):
    """A non-admin token with a non-UUID sub fails closed with 401."""
    tid = await _create_template(client)
    d1 = (await client.post("/devices", json=_device_payload(tid))).json()

    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": "not-a-uuid",
        "username": "broken",
        "role": "user",
    }
    resp = await client.post("/devices/batch", json={"device_ids": [d1["id"]]})
    assert resp.status_code == 401
    assert resp.json()["detail"] == "invalid token subject"


@pytest.mark.asyncio
async def test_batch_admin_passwords_not_redacted(client):
    """Admins keep real password values on the batch route, matching the list
    and single-GET policy (the edit form pre-fills field_data)."""
    tid = await _create_password_template(client)
    d1 = (await client.post("/devices", json=_password_device_payload(tid))).json()

    resp = await client.post("/devices/batch", json={"device_ids": [d1["id"]]})
    assert resp.status_code == 200
    fd = resp.json()["items"][0]["field_data"]
    assert fd["password"] == "s3cr3t-pw"
    assert fd["enable_secret"] == "en@ble"


@pytest.mark.asyncio
async def test_batch_invalid_token_returns_401(no_auth_client):
    resp = await no_auth_client.post(
        "/devices/batch",
        json={"device_ids": [str(uuid.uuid4())]},
        headers={"Authorization": "Bearer garbage"},
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_non_admin_empty_password_value_not_falsely_masked(client):
    """An unset/empty password value is left as-is so a redacted read never
    implies a secret exists where none was set."""
    tid = await _create_password_template(client)
    payload = _password_device_payload(tid)
    payload["field_data"]["password"] = ""
    del payload["field_data"]["enable_secret"]
    created = await client.post("/devices", json=payload)
    device_id = created.json()["id"]

    app.dependency_overrides[get_current_user_payload] = override_auth_user
    with patch(
        "app.routers.devices._resolve_visible_device_ids",
        new=AsyncMock(return_value={uuid.UUID(device_id)}),
    ):
        resp = await client.get(f"/devices/{device_id}")
    assert resp.status_code == 200
    fd = resp.json()["field_data"]
    assert fd["password"] == ""
    assert "enable_secret" not in fd


# --- every device read answers the stored template, driver, and audit values ---


@pytest.mark.asyncio
async def test_every_device_read_answers_the_stored_template_and_driver_fields(client):
    """Section 5's device response: each template and driver field is read from the
    device's own template and driver, on the create answer, the single read, the
    list, the batch, and the internal read. The template is non-exclusive and has a
    part number, so a field left at its schema default cannot pass."""
    driver = await client.post(
        "/drivers",
        data={"name": "Fields Driver", "connection_type": "Layer 2 Switch"},
        files={"file": ("fields.zip", io.BytesIO(b"PK\x03\x04f"), "application/zip")},
    )
    assert driver.status_code == 201, driver.text
    driver = driver.json()
    template = await client.post(
        "/templates",
        json={
            "name": "Fields Template",
            "driver_id": driver["id"],
            "vendor": "Acme",
            "model": "X1",
            "part_number": "PN-77",
            "icon": "data:image/png;base64,QUJD",
            "exclusive": False,
            "sections": [{"name": "S", "fields": [{"key": "k", "label": "K", "type": "string"}]}],
        },
    )
    assert template.status_code == 201, template.text
    template = template.json()
    # A second device on another template, so a read that mixed rows would show.
    await client.post("/devices", json=_device_payload(await _create_template(client)))
    created = await client.post(
        "/devices",
        json={
            "name": "FIELDS-01",
            "template_id": template["id"],
            "topology_type": "PHYSICAL",
            "field_data": {"k": "v"},
        },
    )
    assert created.status_code == 201, created.text
    device_id = created.json()["id"]

    expected = {
        "template_id": template["id"],
        "template_name": "Fields Template",
        "template_icon": "data:image/png;base64,QUJD",
        "template_vendor": "Acme",
        "template_model": "X1",
        "template_part_number": "PN-77",
        "driver_id": driver["id"],
        "driver_name": "Fields Driver",
        "driver_sha256": driver["sha256"],
        "driver_filename": "fields.zip",
        "connection_type": "Layer 2 Switch",
        "exclusive": False,
        "field_data": {"k": "v"},
    }
    listed = (await client.get("/devices", params={"search": "FIELDS-01"})).json()["items"]
    batch = (await client.post("/devices/batch", json={"device_ids": [device_id]})).json()
    internal = await client.get(
        f"/devices/{device_id}/internal", headers={"X-Internal-Token": "test-token"}
    )
    reads = {
        "create": created.json(),
        "get": (await client.get(f"/devices/{device_id}")).json(),
        "list": listed[0],
        "batch": batch["items"][0],
        "internal": internal.json(),
    }
    for where, body in reads.items():
        assert body["id"] == device_id, where
        assert {k: body[k] for k in expected} == expected, where


@pytest.mark.asyncio
async def test_resolve_by_name_answers_only_the_named_devices(client):
    """INV-INT-5: the cross-instance name lookup answers the named devices only; a
    device whose name was not asked for is never in the map."""
    tid = await _create_template(client)
    wanted = (await client.post("/devices", json={**_device_payload(tid), "name": "R-1"})).json()
    await client.post("/devices", json={**_device_payload(tid), "name": "R-2"})
    resp = await client.post(
        "/devices/resolve-by-name",
        json={"names": ["R-1", "R-missing"]},
        headers={"X-Internal-Token": "test-token"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"resolved": {"R-1": wanted["id"]}}
