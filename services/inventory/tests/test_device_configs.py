"""Tests for /devices/{id}/config-versions router (roadmap item #9 iter 1)."""

import io
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"
engine = create_async_engine(TEST_DATABASE_URL, echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def override_get_db():
    async with TestSessionLocal() as session:
        yield session


def override_admin():
    return {"sub": "00000000-0000-0000-0000-000000000001", "username": "admin", "role": "admin"}


def override_user():
    return {"sub": "00000000-0000-0000-0000-000000000002", "username": "viewer", "role": "user"}


_mock_storage: dict[str, bytes] = {}


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    _mock_storage.clear()
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _mock_upload(key: str, data: bytes, content_type: str = "") -> None:
    _mock_storage[key] = data


def _mock_delete(key: str) -> None:
    _mock_storage.pop(key, None)


@pytest.fixture(autouse=True)
def _mock_minio():
    with (
        patch("app.services.driver_service.upload_object", side_effect=_mock_upload),
        patch("app.services.driver_service.delete_object", side_effect=_mock_delete),
    ):
        yield


@pytest.fixture(autouse=True)
def _noop_reservation_guard():
    """Default: no active reservations on the device, so restore proceeds.

    Mirrors cabling's test_topology_versions._noop_reservation_guard fixture
    for the topology-restore lock this guard is patterned after.
    """
    with patch(
        "app.routers.device_configs.find_blocking_reservations_for_device",
        new=AsyncMock(return_value=[]),
    ) as m:
        yield m


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = override_admin
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def user_client():
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = override_user
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


_TEMPLATE = {
    "name": "Firewall",
    "icon": "data:image/png;base64,iVBOR",
    "vendor": "V",
    "model": "M",
    "sections": [
        {
            "name": "General",
            "fields": [{"key": "model", "label": "Model", "type": "string"}],
        }
    ],
}


_driver_counter = 0


async def _create_driver(client, connection_type: str = "Management") -> str:
    global _driver_counter
    _driver_counter += 1
    drv = await client.post(
        "/drivers",
        data={"name": f"Drv{_driver_counter}", "connection_type": connection_type},
        files={"file": ("d.zip", io.BytesIO(b"PK\x03\x04"), "application/zip")},
    )
    assert drv.status_code == 201
    return drv.json()["id"]


async def _create_template(client, connection_type: str = "Management") -> str:
    driver_id = await _create_driver(client, connection_type=connection_type)
    resp = await client.post("/templates", json={**_TEMPLATE, "driver_id": driver_id})
    assert resp.status_code == 201
    return resp.json()["id"]


async def _create_device(client, connection_type: str = "Management") -> str:
    tid = await _create_template(client, connection_type=connection_type)
    resp = await client.post(
        "/devices",
        json={
            "name": f"d-{uuid.uuid4().hex[:6]}",
            "template_id": tid,
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "X"},
        },
    )
    assert resp.status_code == 201
    return resp.json()["id"]


@pytest.mark.asyncio
async def test_create_config_version_happy_path(client):
    device_id = await _create_device(client)
    resp = await client.post(
        f"/devices/{device_id}/config-versions",
        json={
            "config": {"vlan": 100, "ip": "10.0.0.1", "hostname": "fw-1"},
            "description": "first",
        },
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["version_number"] == 1
    assert data["config"]["vlan"] == 100
    assert data["connection_type"] == "Management"
    assert data["author_name"] == "admin"
    assert data["description"] == "first"


@pytest.mark.asyncio
async def test_create_config_version_validates(client):
    device_id = await _create_device(client)
    resp = await client.post(
        f"/devices/{device_id}/config-versions",
        json={"config": {"admin_password": "sneaky"}},
    )
    assert resp.status_code == 422
    assert "admin_password" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_create_config_version_unsupported_connection_type(client):
    device_id = await _create_device(client, connection_type="Layer 1 Switch")
    resp = await client.post(
        f"/devices/{device_id}/config-versions",
        json={"config": {"vlan": 10}},
    )
    assert resp.status_code == 422
    assert "Layer 1 Switch" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_versions_list_paginated(client):
    device_id = await _create_device(client)
    for i in range(3):
        await client.post(
            f"/devices/{device_id}/config-versions",
            json={"config": {"vlan": 100 + i}},
        )
    resp = await client.get(f"/devices/{device_id}/config-versions")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 3
    # newest first
    assert [item["version_number"] for item in data["items"]] == [3, 2, 1]
    # list payload omits config blob
    assert "config" not in data["items"][0]


@pytest.mark.asyncio
async def test_get_config_version_detail(client):
    device_id = await _create_device(client)
    create = await client.post(
        f"/devices/{device_id}/config-versions",
        json={"config": {"vlan": 222, "hostname": "host"}},
    )
    vid = create.json()["id"]
    resp = await client.get(f"/devices/{device_id}/config-versions/{vid}")
    assert resp.status_code == 200
    assert resp.json()["config"] == {"vlan": 222, "hostname": "host"}


@pytest.mark.asyncio
async def test_get_config_version_not_found(client):
    device_id = await _create_device(client)
    resp = await client.get(f"/devices/{device_id}/config-versions/{uuid.uuid4()}")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_diff_config_versions(client):
    device_id = await _create_device(client)
    a = await client.post(f"/devices/{device_id}/config-versions", json={"config": {"vlan": 100}})
    b = await client.post(f"/devices/{device_id}/config-versions", json={"config": {"vlan": 200}})
    aid, bid = a.json()["id"], b.json()["id"]
    resp = await client.get(
        f"/devices/{device_id}/config-versions/diff",
        params={"from": aid, "to": bid},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "vlan" in body["diff"]
    assert "100" in body["diff"]
    assert "200" in body["diff"]
    assert body["version_a"] == aid
    assert body["version_b"] == bid


@pytest.mark.asyncio
async def test_restore_creates_new_version(client):
    device_id = await _create_device(client)
    a = await client.post(f"/devices/{device_id}/config-versions", json={"config": {"vlan": 100}})
    await client.post(f"/devices/{device_id}/config-versions", json={"config": {"vlan": 200}})
    aid = a.json()["id"]

    restore = await client.post(
        f"/devices/{device_id}/config-versions/{aid}/restore",
        json={},
    )
    assert restore.status_code == 201
    rdata = restore.json()
    assert rdata["version_number"] == 3
    assert rdata["config"] == {"vlan": 100}
    assert rdata["restored_from_id"] == aid

    versions = await client.get(f"/devices/{device_id}/config-versions")
    assert versions.json()["items"][0]["version_number"] == 3


@pytest.mark.asyncio
async def test_restore_not_found(client):
    device_id = await _create_device(client)
    resp = await client.post(
        f"/devices/{device_id}/config-versions/{uuid.uuid4()}/restore",
        json={},
    )
    assert resp.status_code == 404


# ---- current_config_version_id pointer semantics ----
#
# The pointer means "what version is currently applied on the device". The
# previous behavior flipped it on every save, which broke that meaning: a
# draft you never applied still showed as "current". These tests fix that
# behavior contract.


async def _read_device_current_pointer(device_id: str) -> str | None:
    """Read device.current_config_version_id directly from the test DB."""
    from app.models.device import Device  # noqa: PLC0415

    async with TestSessionLocal() as session:
        device = await session.get(Device, uuid.UUID(device_id))
        assert device is not None
        return str(device.current_config_version_id) if device.current_config_version_id else None


@pytest.mark.asyncio
async def test_create_version_does_not_flip_current_pointer(client):
    """Saving a new config version is a draft; the device's current pointer must not move."""
    device_id = await _create_device(client)
    await client.post(
        f"/devices/{device_id}/config-versions",
        json={"config": {"vlan": 100}},
    )
    assert await _read_device_current_pointer(device_id) is None


@pytest.mark.asyncio
async def test_restore_does_not_flip_current_pointer(client):
    """Restoring a prior version also creates a draft; pointer must not move."""
    device_id = await _create_device(client)
    first = await client.post(f"/devices/{device_id}/config-versions", json={"config": {"vlan": 1}})
    await client.post(f"/devices/{device_id}/config-versions/{first.json()['id']}/restore", json={})
    assert await _read_device_current_pointer(device_id) is None


@pytest.mark.asyncio
async def test_apply_success_flips_current_pointer(client):
    """On a successful apply, the pointer moves to the applied version."""
    device_id = await _create_device(client)
    v = await client.post(f"/devices/{device_id}/config-versions", json={"config": {"vlan": 100}})
    vid = v.json()["id"]
    assert await _read_device_current_pointer(device_id) is None

    class FakeResponse:
        status_code = 200

        def json(self, **_kwargs):
            return {"id": "33333333-3333-3333-3333-333333333333", "status": "SUCCESS"}

        @property
        def text(self):
            return ""

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json, headers=None):
            return FakeResponse()

    with patch("app.routers.device_configs.httpx.AsyncClient", lambda **kw: FakeClient()):
        resp = await client.post(
            f"/devices/{device_id}/config-versions/{vid}/apply",
            headers={"Authorization": "Bearer t"},
        )
    assert resp.status_code == 200
    assert resp.json()["status"] == "success"
    assert await _read_device_current_pointer(device_id) == vid


@pytest.mark.asyncio
async def test_apply_failure_does_not_flip_current_pointer(client):
    """A failed apply must NOT move the pointer; device stays on whatever was last applied."""
    device_id = await _create_device(client)
    v = await client.post(f"/devices/{device_id}/config-versions", json={"config": {"vlan": 100}})
    vid = v.json()["id"]

    class FakeResponse:
        status_code = 200  # execution service responded, but the run itself failed

        def json(self, **_kwargs):
            return {
                "id": "44444444-4444-4444-4444-444444444444",
                "status": "FAILED",
                "error": "device unreachable",
            }

        @property
        def text(self):
            return ""

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json, headers=None):
            return FakeResponse()

    with patch("app.routers.device_configs.httpx.AsyncClient", lambda **kw: FakeClient()):
        resp = await client.post(
            f"/devices/{device_id}/config-versions/{vid}/apply",
            headers={"Authorization": "Bearer t"},
        )
    assert resp.status_code == 200
    assert resp.json()["status"] == "failed"
    assert await _read_device_current_pointer(device_id) is None


@pytest.mark.asyncio
async def test_apply_calls_execution_with_method_kwargs(client):
    device_id = await _create_device(client)
    create = await client.post(
        f"/devices/{device_id}/config-versions",
        json={"config": {"vlan": 555, "ip": "10.0.0.5"}},
    )
    vid = create.json()["id"]

    captured: dict[str, object] = {}

    class FakeResponse:
        status_code = 200

        def json(self, **_kwargs):
            return {"id": "11111111-1111-1111-1111-111111111111", "status": "SUCCESS"}

        @property
        def text(self):
            return ""

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json, headers=None):
            captured["url"] = url
            captured["body"] = json
            captured["headers"] = headers
            return FakeResponse()

    with patch("app.routers.device_configs.httpx.AsyncClient", lambda **kw: FakeClient()):
        resp = await client.post(
            f"/devices/{device_id}/config-versions/{vid}/apply",
            headers={"Authorization": "Bearer t"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "success"
    assert body["run_id"] == "11111111-1111-1111-1111-111111111111"
    assert captured["body"]["action"] == "configure"
    assert captured["body"]["method_kwargs"] == {"vlan": 555, "ip": "10.0.0.5"}
    assert captured["body"]["config_version_id"] == vid
    assert captured["body"]["device_id"] == device_id


@pytest.mark.asyncio
async def test_apply_reports_execution_403_by_status_only(user_client):
    """Non-admin /execute returns 403; apply should mark the result failed."""
    # Create device + config under admin first by switching overrides.
    app.dependency_overrides[get_current_user_payload] = override_admin
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        device_id = await _create_device(ac)
        create = await ac.post(
            f"/devices/{device_id}/config-versions",
            json={"config": {"vlan": 100}},
        )
        vid = create.json()["id"]
    app.dependency_overrides[get_current_user_payload] = override_user

    class FakeResponse:
        status_code = 403

        def json(self, **_kwargs):
            return {"detail": "Admin access required"}

        @property
        def text(self):
            return "Admin access required"

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json, headers=None):
            return FakeResponse()

    # The inventory apply gate admits this caller (manage grant); the 403 under
    # test is the downstream execution service's, surfaced as a failed result.
    with (
        patch("app.routers.device_configs.httpx.AsyncClient", lambda **kw: FakeClient()),
        patch(
            "app.routers.device_configs._user_has_explicit_manage",
            new=AsyncMock(return_value=True),
        ),
    ):
        resp = await user_client.post(
            f"/devices/{device_id}/config-versions/{vid}/apply",
            headers={"Authorization": "Bearer t"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "failed"
    # The status only (issue #1093): execution's plain string detail is not relayed.
    assert body["error"] == "execution answered HTTP 403"


@pytest.mark.asyncio
async def test_apply_succeeds_for_non_admin_with_acl_grant(user_client):
    """A non-admin with a manage grant on the device can apply (success).

    The inventory apply gate now requires manage-or-active-reservation (matching
    create/restore/schedule); this test grants it, stubs execution's response as
    a success, and verifies the inventory router surfaces that success.
    """
    app.dependency_overrides[get_current_user_payload] = override_admin
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        device_id = await _create_device(ac)
        create = await ac.post(
            f"/devices/{device_id}/config-versions",
            json={"config": {"vlan": 100}},
        )
        vid = create.json()["id"]
    app.dependency_overrides[get_current_user_payload] = override_user

    class FakeResponse:
        status_code = 200

        def json(self, **_kwargs):
            return {"id": "22222222-2222-2222-2222-222222222222", "status": "SUCCESS"}

        @property
        def text(self):
            return ""

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json, headers=None):
            return FakeResponse()

    with (
        patch("app.routers.device_configs.httpx.AsyncClient", lambda **kw: FakeClient()),
        patch(
            "app.routers.device_configs._user_has_explicit_manage",
            new=AsyncMock(return_value=True),
        ),
    ):
        resp = await user_client.post(
            f"/devices/{device_id}/config-versions/{vid}/apply",
            headers={"Authorization": "Bearer t"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "success"
    assert body["run_id"] == "22222222-2222-2222-2222-222222222222"


@pytest.mark.asyncio
async def test_create_config_for_unknown_device(client):
    fake = uuid.uuid4()
    resp = await client.post(
        f"/devices/{fake}/config-versions",
        json={"config": {"vlan": 1}},
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_layer2_switch_vlan_assignments_validated(client):
    """Layer 2 Switch schema accepts vlan_assignments and rejects unknown keys."""
    device_id = await _create_device(client, connection_type="Layer 2 Switch")
    ok = await client.post(
        f"/devices/{device_id}/config-versions",
        json={"config": {"vlan_assignments": {"eth1": 100, "eth2": 200}}},
    )
    assert ok.status_code == 201
    bad = await client.post(
        f"/devices/{device_id}/config-versions",
        json={"config": {"vlan_assignments": {"eth1": 5000}}},
    )
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_diff_with_same_versions(client):
    device_id = await _create_device(client)
    create = await client.post(
        f"/devices/{device_id}/config-versions", json={"config": {"vlan": 1}}
    )
    vid = create.json()["id"]
    resp = await client.get(
        f"/devices/{device_id}/config-versions/diff",
        params={"from": vid, "to": vid},
    )
    assert resp.status_code == 200
    # No changes -> empty diff body.
    assert resp.json()["diff"] == ""


# ---- Apply jobs (roadmap #9 iter 2 piece B) ------------------------------


def _future(seconds: int = 60) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


@pytest.mark.asyncio
async def test_schedule_apply_job(client):
    device_id = await _create_device(client)
    create = await client.post(
        f"/devices/{device_id}/config-versions",
        json={"config": {"vlan": 100}},
    )
    vid = create.json()["id"]
    sched = await client.post(
        f"/devices/{device_id}/config-versions/{vid}/schedule",
        json={"scheduled_for": _future(120)},
    )
    assert sched.status_code == 201
    body = sched.json()
    assert body["status"] == "pending"
    assert body["device_id"] == device_id
    assert body["version_id"] == vid


@pytest.mark.asyncio
async def test_schedule_apply_job_rejects_past_timestamp(client):
    """scheduled_for in the past must 422; the scheduler does not catch up missed runs."""
    device_id = await _create_device(client)
    create = await client.post(
        f"/devices/{device_id}/config-versions",
        json={"config": {"vlan": 100}},
    )
    vid = create.json()["id"]
    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    resp = await client.post(
        f"/devices/{device_id}/config-versions/{vid}/schedule",
        json={"scheduled_for": past},
    )
    assert resp.status_code == 422
    assert "future" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_schedule_apply_job_rejects_exactly_now(client):
    """scheduled_for == now is rejected to dodge clock-skew fire-before-create races."""
    device_id = await _create_device(client)
    create = await client.post(
        f"/devices/{device_id}/config-versions",
        json={"config": {"vlan": 100}},
    )
    vid = create.json()["id"]
    # Sub-second past is also past; pick now() to land just at-or-before the handler's clock read.
    now = datetime.now(timezone.utc).isoformat()
    resp = await client.post(
        f"/devices/{device_id}/config-versions/{vid}/schedule",
        json={"scheduled_for": now},
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_schedule_apply_job_unknown_version(client):
    device_id = await _create_device(client)
    fake_version = str(uuid.uuid4())
    resp = await client.post(
        f"/devices/{device_id}/config-versions/{fake_version}/schedule",
        json={"scheduled_for": _future()},
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_list_apply_jobs(client):
    device_id = await _create_device(client)
    create = await client.post(
        f"/devices/{device_id}/config-versions",
        json={"config": {"vlan": 100}},
    )
    vid = create.json()["id"]
    for i in range(3):
        await client.post(
            f"/devices/{device_id}/config-versions/{vid}/schedule",
            json={"scheduled_for": _future(60 + i * 60)},
        )
    resp = await client.get(f"/devices/{device_id}/apply-jobs")
    assert resp.status_code == 200
    assert resp.json()["total"] == 3
    # newest scheduled first
    items = resp.json()["items"]
    assert items[0]["scheduled_for"] > items[2]["scheduled_for"]


@pytest.mark.asyncio
async def test_cancel_pending_job(client):
    device_id = await _create_device(client)
    create = await client.post(
        f"/devices/{device_id}/config-versions",
        json={"config": {"vlan": 100}},
    )
    vid = create.json()["id"]
    sched = await client.post(
        f"/devices/{device_id}/config-versions/{vid}/schedule",
        json={"scheduled_for": _future()},
    )
    job_id = sched.json()["id"]

    resp = await client.delete(f"/apply-jobs/{job_id}")
    assert resp.status_code == 204

    listed = await client.get(f"/devices/{device_id}/apply-jobs")
    assert listed.json()["items"][0]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_other_users_job_forbidden(client):
    """Admin schedules a job; non-admin non-owner cannot cancel it."""
    device_id = await _create_device(client)
    create = await client.post(
        f"/devices/{device_id}/config-versions",
        json={"config": {"vlan": 100}},
    )
    vid = create.json()["id"]
    sched = await client.post(
        f"/devices/{device_id}/config-versions/{vid}/schedule",
        json={"scheduled_for": _future()},
    )
    job_id = sched.json()["id"]

    # Switch to user, attempt cancel.
    app.dependency_overrides[get_current_user_payload] = override_user
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.delete(f"/apply-jobs/{job_id}")
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_cancel_already_cancelled_job(client):
    device_id = await _create_device(client)
    create = await client.post(
        f"/devices/{device_id}/config-versions",
        json={"config": {"vlan": 100}},
    )
    vid = create.json()["id"]
    sched = await client.post(
        f"/devices/{device_id}/config-versions/{vid}/schedule",
        json={"scheduled_for": _future()},
    )
    job_id = sched.json()["id"]
    await client.delete(f"/apply-jobs/{job_id}")
    second = await client.delete(f"/apply-jobs/{job_id}")
    assert second.status_code == 409


# ---- driver-published config schema (issue #23, slice 4) ----
#
# create/restore prefer the driver-published schema over the registry, with a
# fail-open fallback to the registry when execution is unreachable. We patch the
# resolver (published_schema_for_device) at the router boundary so these stay
# pure unit tests with no execution service.

# A published schema narrower than the Management registry: only hostname,
# additionalProperties:false. The registry would accept `vlan`/`ip`; this does
# not, which is how we prove the published schema overrides the registry.
_PUBLISHED_MGMT_SCHEMA = {
    "type": "object",
    "properties": {"hostname": {"type": "string", "maxLength": 16}},
    "additionalProperties": False,
}


@pytest.mark.asyncio
async def test_create_uses_published_schema_accept(client):
    device_id = await _create_device(client)
    with patch(
        "app.routers.device_configs.published_schema_for_device",
        new=AsyncMock(return_value=_PUBLISHED_MGMT_SCHEMA),
    ):
        resp = await client.post(
            f"/devices/{device_id}/config-versions",
            json={"config": {"hostname": "fw-1"}},
        )
    assert resp.status_code == 201
    assert resp.json()["config"] == {"hostname": "fw-1"}


@pytest.mark.asyncio
async def test_create_published_schema_overrides_registry_reject(client):
    """`vlan` is accepted by the Management registry but NOT by the published
    schema (additionalProperties:false), so the published schema rejects it."""
    device_id = await _create_device(client)
    with patch(
        "app.routers.device_configs.published_schema_for_device",
        new=AsyncMock(return_value=_PUBLISHED_MGMT_SCHEMA),
    ):
        resp = await client.post(
            f"/devices/{device_id}/config-versions",
            json={"config": {"vlan": 100}},
        )
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    # role-prefixed, schema-validation wording
    assert "schema validation" in detail


@pytest.mark.asyncio
async def test_create_falls_back_to_registry_when_no_published_schema(client):
    """has_schema:False resolves to None; validation uses the registry, which
    accepts `vlan` and `ip`."""
    device_id = await _create_device(client)
    with patch(
        "app.routers.device_configs.published_schema_for_device",
        new=AsyncMock(return_value=None),
    ):
        resp = await client.post(
            f"/devices/{device_id}/config-versions",
            json={"config": {"vlan": 100, "ip": "10.0.0.1"}},
        )
    assert resp.status_code == 201


@pytest.mark.asyncio
async def test_create_fails_open_to_registry_when_execution_unreachable(client):
    """If the resolver returns None because execution was unreachable, the write
    still succeeds against the registry rather than 503-ing."""
    device_id = await _create_device(client)
    # published_schema_for_device already fails open to None internally; emulate
    # that here. The write must succeed against the registry.
    with patch(
        "app.routers.device_configs.published_schema_for_device",
        new=AsyncMock(return_value=None),
    ):
        resp = await client.post(
            f"/devices/{device_id}/config-versions",
            json={"config": {"vlan": 4094}},
        )
    assert resp.status_code == 201


@pytest.mark.asyncio
async def test_create_unsafe_published_schema_falls_back_to_registry(client):
    """A hostile published schema (remote $ref) must not break the write; the
    router catches PublishedSchemaError and falls back to the registry."""
    device_id = await _create_device(client)
    hostile = {
        "type": "object",
        "properties": {"x": {"$ref": "http://169.254.169.254/latest/"}},
    }
    with patch(
        "app.routers.device_configs.published_schema_for_device",
        new=AsyncMock(return_value=hostile),
    ):
        # registry accepts {"vlan": 10}; the hostile published schema is rejected
        # and we fall back to the registry, so this succeeds.
        resp = await client.post(
            f"/devices/{device_id}/config-versions",
            json={"config": {"vlan": 10}},
        )
    assert resp.status_code == 201


@pytest.mark.asyncio
async def test_restore_re_validates_against_published_schema(client):
    """A previously-saved config that the now-tightened published schema rejects
    must 422 on restore, not silently restore an invalid config."""
    device_id = await _create_device(client)
    # First save passes the registry (no published schema yet).
    with patch(
        "app.routers.device_configs.published_schema_for_device",
        new=AsyncMock(return_value=None),
    ):
        created = await client.post(
            f"/devices/{device_id}/config-versions",
            json={"config": {"vlan": 100}},
        )
    vid = created.json()["id"]

    # Driver later publishes a schema that forbids `vlan`; restore must 422.
    with patch(
        "app.routers.device_configs.published_schema_for_device",
        new=AsyncMock(return_value=_PUBLISHED_MGMT_SCHEMA),
    ):
        restore = await client.post(
            f"/devices/{device_id}/config-versions/{vid}/restore",
            json={},
        )
    assert restore.status_code == 422


# ---- a refusal never quotes the config (issue #1457) ----
#
# The 422 names where the config is wrong and which rule it broke, never a value
# from it. The published schema is the FRR management driver's, read from
# drivers/frr_mgmt/driver.py as shipped.

_CANARY = "S3cr3t-Canary-9d1e"


def _frr_published_schema() -> dict:
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[3] / "drivers" / "frr_mgmt" / "driver.py"
    spec = importlib.util.spec_from_file_location("frr_mgmt_schema_for_inventory", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Driver.config_schema()


_FRR_SCHEMA = _frr_published_schema()


def _log_text(records) -> str:
    """Every captured line as the service's formatter writes it, except
    aiosqlite's DEBUG lines (bound SQL parameters of the test-only driver)."""
    from herd_common.logging import JSONFormatter

    formatter = JSONFormatter("inventory")
    return "\n".join(
        formatter.format(record) for record in records if not record.name.startswith("aiosqlite")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("schema", "config", "expected"),
    [
        (
            _FRR_SCHEMA,
            {"commands": [f"neighbor 192.0.2.1 password {_CANARY} " + "x" * 500]},
            "at commands[0]: must be at most 512 characters long",
        ),
        (
            _FRR_SCHEMA,
            {"commands": [f"neighbor 192.0.2.1 password {_CANARY}"] + ["!"] * 100},
            "at commands: must have at most 100 items",
        ),
        (
            _FRR_SCHEMA,
            {"command": [f"enable password {_CANARY}"]},
            "at command: must be of type string",
        ),
        (
            {
                "type": "object",
                "properties": {"password": {"type": "string", "pattern": "^[a-z]+$"}},
            },
            {"password": _CANARY},
            "at ['password']: must match the schema's pattern",
        ),
        (None, {"hostname": _CANARY * 10}, "at hostname: must be at most 128 characters long"),
    ],
    ids=["frr-maxLength", "frr-maxItems", "frr-type", "published-pattern", "registry-maxLength"],
)
async def test_create_refusal_never_quotes_the_config(client, caplog, schema, config, expected):
    device_id = await _create_device(client)
    name = (await client.get(f"/devices/{device_id}")).json()["name"]
    with (
        patch(
            "app.routers.device_configs.published_schema_for_device",
            new=AsyncMock(return_value=schema),
        ),
        caplog.at_level("DEBUG"),
    ):
        resp = await client.post(f"/devices/{device_id}/config-versions", json={"config": config})
    assert resp.status_code == 422
    assert resp.json()["detail"] == f"device '{name}': config failed schema validation {expected}"
    assert _CANARY not in resp.text
    assert _CANARY not in _log_text(caplog.records)
    # Nothing was stored.
    versions = await client.get(f"/devices/{device_id}/config-versions")
    assert versions.json()["total"] == 0


@pytest.mark.asyncio
async def test_restore_refusal_never_quotes_the_stored_config(client, caplog):
    """A version saved under the registry, refused on restore by a schema the
    driver published later: the 422 names the field and the rule only."""
    device_id = await _create_device(client)
    name = (await client.get(f"/devices/{device_id}")).json()["name"]
    with patch(
        "app.routers.device_configs.published_schema_for_device",
        new=AsyncMock(return_value=None),
    ):
        created = await client.post(
            f"/devices/{device_id}/config-versions", json={"config": {"hostname": _CANARY}}
        )
    assert created.status_code == 201
    vid = created.json()["id"]

    with (
        patch(
            "app.routers.device_configs.published_schema_for_device",
            new=AsyncMock(return_value=_PUBLISHED_MGMT_SCHEMA),
        ),
        caplog.at_level("DEBUG"),
    ):
        restore = await client.post(f"/devices/{device_id}/config-versions/{vid}/restore", json={})
    assert restore.status_code == 422
    assert restore.json()["detail"] == (
        f"device '{name}': config failed schema validation at hostname: "
        "must be at most 16 characters long"
    )
    assert _CANARY not in restore.text
    assert _CANARY not in _log_text(caplog.records)


# --- GET /devices/{id}/config-versions/latest/internal (issue #20) ---


@pytest.mark.asyncio
async def test_latest_internal_returns_highest_version(client):
    """The internal endpoint serves the newest version with its full config."""
    device_id = await _create_device(client)
    for i in range(3):
        resp = await client.post(
            f"/devices/{device_id}/config-versions",
            json={"config": {"vlan": 100 + i}},
        )
        assert resp.status_code == 201

    resp = await client.get(
        f"/devices/{device_id}/config-versions/latest/internal",
        headers={"X-Internal-Token": "test-token"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["version_number"] == 3
    assert data["config"] == {"vlan": 102}


@pytest.mark.asyncio
async def test_latest_internal_bad_token(client):
    device_id = await _create_device(client)
    resp = await client.get(
        f"/devices/{device_id}/config-versions/latest/internal",
        headers={"X-Internal-Token": "wrong"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_latest_internal_missing_token(client):
    device_id = await _create_device(client)
    resp = await client.get(f"/devices/{device_id}/config-versions/latest/internal")
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_latest_internal_no_versions_404(client):
    device_id = await _create_device(client)
    resp = await client.get(
        f"/devices/{device_id}/config-versions/latest/internal",
        headers={"X-Internal-Token": "test-token"},
    )
    assert resp.status_code == 404
    assert "No config versions" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_latest_internal_unknown_device_404(client):
    resp = await client.get(
        f"/devices/{uuid.uuid4()}/config-versions/latest/internal",
        headers={"X-Internal-Token": "test-token"},
    )
    assert resp.status_code == 404


# --- Group-visibility gate on the three JWT-gated reads (issue #718) ---
#
# `list_config_versions`, `diff_config_versions`, and `get_config_version` now
# apply the same non-admin group-visibility gate as `GET /devices/{id}`: a
# device outside the caller's groups 404s with the identical detail as the
# device read, so the two endpoints cannot be used to tell "hidden" from
# "absent". Admins stay unfiltered. Mirrors
# test_devices.test_get_device_non_admin_denied_when_not_visible.
#
# One shared AsyncClient per test (built directly, not via the `client`/
# `user_client` fixtures): the device and its versions are seeded as admin,
# then the identity override is switched to a plain user for the read under
# test, all against the same app instance. Using both fixtures at once would
# race their dependency-override setup against each other.


async def _seed_device_with_two_versions(ac) -> tuple[str, str, str]:
    """As admin: create a device with two config versions; return
    (device_id, version_id_1, version_id_2)."""
    device_id = await _create_device(ac)
    v1 = await ac.post(
        f"/devices/{device_id}/config-versions",
        json={"config": {"vlan": 10}, "description": "v1"},
    )
    assert v1.status_code == 201, v1.text
    v2 = await ac.post(
        f"/devices/{device_id}/config-versions",
        json={"config": {"vlan": 20}, "description": "v2"},
    )
    assert v2.status_code == 201, v2.text
    return device_id, v1.json()["id"], v2.json()["id"]


@pytest.mark.asyncio
async def test_list_config_versions_non_admin_denied_when_not_visible():
    app.dependency_overrides[get_db] = override_get_db
    try:
        app.dependency_overrides[get_current_user_payload] = override_admin
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            device_id, _, _ = await _seed_device_with_two_versions(ac)

        app.dependency_overrides[get_current_user_payload] = override_user
        with patch(
            "app.services.device_visibility._resolve_visible_device_ids",
            new=AsyncMock(return_value=set()),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                resp = await ac.get(f"/devices/{device_id}/config-versions")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Device not found"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_list_config_versions_non_admin_allowed_when_visible():
    app.dependency_overrides[get_db] = override_get_db
    try:
        app.dependency_overrides[get_current_user_payload] = override_admin
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            device_id, _, _ = await _seed_device_with_two_versions(ac)

        app.dependency_overrides[get_current_user_payload] = override_user
        with patch(
            "app.services.device_visibility._resolve_visible_device_ids",
            new=AsyncMock(return_value={uuid.UUID(device_id)}),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                resp = await ac.get(f"/devices/{device_id}/config-versions")
        assert resp.status_code == 200
        assert resp.json()["total"] == 2
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_list_config_versions_admin_unfiltered(client):
    device_id, _, _ = await _seed_device_with_two_versions(client)

    # Admin never consults visibility at all; patch it to blow up to prove
    # the admin path never calls it.
    with patch(
        "app.services.device_visibility._resolve_visible_device_ids",
        new=AsyncMock(side_effect=AssertionError("admin must not check visibility")),
    ):
        resp = await client.get(f"/devices/{device_id}/config-versions")
    assert resp.status_code == 200
    assert resp.json()["total"] == 2


@pytest.mark.asyncio
async def test_diff_config_versions_non_admin_denied_when_not_visible():
    app.dependency_overrides[get_db] = override_get_db
    try:
        app.dependency_overrides[get_current_user_payload] = override_admin
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            device_id, v1, v2 = await _seed_device_with_two_versions(ac)

        app.dependency_overrides[get_current_user_payload] = override_user
        with patch(
            "app.services.device_visibility._resolve_visible_device_ids",
            new=AsyncMock(return_value=set()),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                resp = await ac.get(f"/devices/{device_id}/config-versions/diff?from={v1}&to={v2}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Device not found"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_diff_config_versions_non_admin_allowed_when_visible():
    app.dependency_overrides[get_db] = override_get_db
    try:
        app.dependency_overrides[get_current_user_payload] = override_admin
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            device_id, v1, v2 = await _seed_device_with_two_versions(ac)

        app.dependency_overrides[get_current_user_payload] = override_user
        with patch(
            "app.services.device_visibility._resolve_visible_device_ids",
            new=AsyncMock(return_value={uuid.UUID(device_id)}),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                resp = await ac.get(f"/devices/{device_id}/config-versions/diff?from={v1}&to={v2}")
        assert resp.status_code == 200
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_diff_config_versions_admin_unfiltered(client):
    device_id, v1, v2 = await _seed_device_with_two_versions(client)

    with patch(
        "app.services.device_visibility._resolve_visible_device_ids",
        new=AsyncMock(side_effect=AssertionError("admin must not check visibility")),
    ):
        resp = await client.get(f"/devices/{device_id}/config-versions/diff?from={v1}&to={v2}")
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_get_config_version_non_admin_denied_when_not_visible():
    app.dependency_overrides[get_db] = override_get_db
    try:
        app.dependency_overrides[get_current_user_payload] = override_admin
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            device_id, v1, _ = await _seed_device_with_two_versions(ac)

        app.dependency_overrides[get_current_user_payload] = override_user
        with patch(
            "app.services.device_visibility._resolve_visible_device_ids",
            new=AsyncMock(return_value=set()),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                resp = await ac.get(f"/devices/{device_id}/config-versions/{v1}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Device not found"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_get_config_version_non_admin_allowed_when_visible():
    app.dependency_overrides[get_db] = override_get_db
    try:
        app.dependency_overrides[get_current_user_payload] = override_admin
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            device_id, v1, _ = await _seed_device_with_two_versions(ac)

        app.dependency_overrides[get_current_user_payload] = override_user
        with patch(
            "app.services.device_visibility._resolve_visible_device_ids",
            new=AsyncMock(return_value={uuid.UUID(device_id)}),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                resp = await ac.get(f"/devices/{device_id}/config-versions/{v1}")
        assert resp.status_code == 200
        assert resp.json()["id"] == v1
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_get_config_version_admin_unfiltered(client):
    device_id, v1, _ = await _seed_device_with_two_versions(client)

    with patch(
        "app.services.device_visibility._resolve_visible_device_ids",
        new=AsyncMock(side_effect=AssertionError("admin must not check visibility")),
    ):
        resp = await client.get(f"/devices/{device_id}/config-versions/{v1}")
    assert resp.status_code == 200
    assert resp.json()["id"] == v1


@pytest.mark.asyncio
async def test_config_version_reads_404_detail_matches_device_read():
    """The config-version-read 404 must be indistinguishable from the device
    read's 404 (same status, same detail), so the endpoint cannot be used to
    tell "hidden" from "absent" (issue #718)."""
    app.dependency_overrides[get_db] = override_get_db
    try:
        app.dependency_overrides[get_current_user_payload] = override_admin
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            device_id, v1, _ = await _seed_device_with_two_versions(ac)

        app.dependency_overrides[get_current_user_payload] = override_user
        with patch(
            "app.services.device_visibility._resolve_visible_device_ids",
            new=AsyncMock(return_value=set()),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                config_resp = await ac.get(f"/devices/{device_id}/config-versions/{v1}")

        with patch(
            "app.routers.devices._resolve_visible_device_ids",
            new=AsyncMock(return_value=set()),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                device_resp = await ac.get(f"/devices/{device_id}")

        assert config_resp.status_code == device_resp.status_code == 404
        assert config_resp.json()["detail"] == device_resp.json()["detail"]
    finally:
        app.dependency_overrides.clear()


# ---- version numbering under concurrent writes (issue #1095) ----


def test_model_declares_unique_device_version_index():
    """A schema built by create_all must carry the unique index migration 0013 made,
    or concurrent creates on a fresh install store the same number twice."""
    from app.models.device_config_version import DeviceConfigVersion  # noqa: PLC0415

    indexes = {ix.name: ix for ix in DeviceConfigVersion.__table__.indexes}
    ix = indexes["ix_device_config_versions_device_version"]
    assert ix.unique is True
    assert [c.name for c in ix.columns] == ["device_id", "version_number"]


@pytest.mark.asyncio
async def test_create_all_schema_refuses_duplicate_version_number(client):
    """The create_all schema (the one these tests run on) enforces uniqueness."""
    from app.models.device_config_version import DeviceConfigVersion  # noqa: PLC0415
    from sqlalchemy.exc import IntegrityError  # noqa: PLC0415

    device_id = uuid.UUID(await _create_device(client))
    async with TestSessionLocal() as session:
        for _ in range(2):
            session.add(
                DeviceConfigVersion(
                    device_id=device_id,
                    version_number=1,
                    connection_type="Management",
                    config={},
                    created_by=uuid.uuid4(),
                )
            )
        with pytest.raises(IntegrityError):
            await session.commit()


def _colliding_numbers(collisions: int):
    """A stand-in for _next_version_number that answers 1 (already taken) for the
    first `collisions` calls, as a concurrent writer that won the race would make
    the read look, then answers the real max+1."""
    from app.routers import device_configs  # noqa: PLC0415

    real = device_configs._next_version_number
    calls = {"n": 0}

    async def fake(db, device_id):
        calls["n"] += 1
        if calls["n"] <= collisions:
            return 1
        return await real(db, device_id)

    return fake, calls


@pytest.mark.asyncio
async def test_create_retries_after_version_number_collision(client):
    device_id = await _create_device(client)
    first = await client.post(f"/devices/{device_id}/config-versions", json={"config": {"vlan": 1}})
    assert first.json()["version_number"] == 1

    fake, calls = _colliding_numbers(2)
    with patch("app.routers.device_configs._next_version_number", new=fake):
        resp = await client.post(
            f"/devices/{device_id}/config-versions", json={"config": {"vlan": 2}}
        )
    assert resp.status_code == 201
    assert resp.json()["version_number"] == 2
    assert resp.json()["config"] == {"vlan": 2}
    assert calls["n"] == 3
    listing = await client.get(f"/devices/{device_id}/config-versions")
    assert [i["version_number"] for i in listing.json()["items"]] == [2, 1]


@pytest.mark.asyncio
async def test_restore_retries_after_version_number_collision(client):
    device_id = await _create_device(client)
    first = await client.post(f"/devices/{device_id}/config-versions", json={"config": {"vlan": 1}})
    fake, _ = _colliding_numbers(1)
    with patch("app.routers.device_configs._next_version_number", new=fake):
        resp = await client.post(
            f"/devices/{device_id}/config-versions/{first.json()['id']}/restore", json={}
        )
    assert resp.status_code == 201
    assert resp.json()["version_number"] == 2
    assert resp.json()["restored_from_id"] == first.json()["id"]


@pytest.mark.asyncio
async def test_create_answers_409_when_version_allocation_keeps_colliding(client):
    device_id = await _create_device(client)
    await client.post(f"/devices/{device_id}/config-versions", json={"config": {"vlan": 1}})

    fake, calls = _colliding_numbers(10_000)
    with patch("app.routers.device_configs._next_version_number", new=fake):
        resp = await client.post(
            f"/devices/{device_id}/config-versions", json={"config": {"vlan": 2}}
        )
    assert resp.status_code == 409
    assert resp.json()["detail"] == (
        "Could not allocate a config version number under concurrent writes; retry the request"
    )
    assert calls["n"] == 5
    listing = await client.get(f"/devices/{device_id}/config-versions")
    assert listing.json()["total"] == 1


# ---- cancel versus the scheduler's claim (issue #1088) ----


async def _sibling_device(client, device_id: str) -> str:
    """A second device on the first one's template (template names are unique)."""
    template_id = (await client.get(f"/devices/{device_id}")).json()["template_id"]
    resp = await client.post(
        "/devices",
        json={
            "name": f"d-{uuid.uuid4().hex[:6]}",
            "template_id": template_id,
            "topology_type": "PHYSICAL",
            "field_data": {"model": "X"},
        },
    )
    assert resp.status_code == 201
    return resp.json()["id"]


async def _schedule_job(client, device_id: str | None = None) -> tuple[str, str]:
    if device_id is None:
        device_id = await _create_device(client)
    create = await client.post(
        f"/devices/{device_id}/config-versions", json={"config": {"vlan": 7}}
    )
    sched = await client.post(
        f"/devices/{device_id}/config-versions/{create.json()['id']}/schedule",
        json={"scheduled_for": _future()},
    )
    assert sched.status_code == 201
    return device_id, sched.json()["id"]


async def _job_status(job_id: str) -> str:
    from app.models.device_config_apply_job import DeviceConfigApplyJob  # noqa: PLC0415

    async with TestSessionLocal() as session:
        job = await session.get(DeviceConfigApplyJob, uuid.UUID(job_id))
        return job.status


@pytest.mark.asyncio
async def test_cancel_loses_to_a_claim_that_committed_after_its_read(client):
    """The claim lands between the cancel's read (pending) and its write: the cancel
    must change nothing and answer 409, never 204 over a job that is firing."""
    from app.models.device_config_apply_job import DeviceConfigApplyJob  # noqa: PLC0415
    from app.routers.apply_jobs import cancel_apply_job  # noqa: PLC0415
    from fastapi import HTTPException  # noqa: PLC0415
    from sqlalchemy import update  # noqa: PLC0415

    device_id, job_id = await _schedule_job(client)
    # Another device's pending job: the re-read after the lost swap reads this job's
    # status only, and the other job stays pending.
    _, other_job_id = await _schedule_job(client, await _sibling_device(client, device_id))
    async with TestSessionLocal() as cancel_session:
        # The cancel's read: the row is pending in this session's identity map.
        stale = await cancel_session.get(DeviceConfigApplyJob, uuid.UUID(job_id))
        assert stale.status == "pending"
        # The scheduler's claim commits from another session.
        async with TestSessionLocal() as claim_session:
            claim = await claim_session.execute(
                update(DeviceConfigApplyJob)
                .where(
                    DeviceConfigApplyJob.id == uuid.UUID(job_id),
                    DeviceConfigApplyJob.status == "pending",
                )
                .values(status="running")
            )
            await claim_session.commit()
            assert claim.rowcount == 1
        with pytest.raises(HTTPException) as exc:
            await cancel_apply_job(uuid.UUID(job_id), payload=override_admin(), db=cancel_session)
    assert exc.value.status_code == 409
    assert exc.value.detail == "Job is 'running', not cancellable"
    assert await _job_status(job_id) == "running"
    assert await _job_status(other_job_id) == "pending"


@pytest.mark.asyncio
async def test_cancelled_job_is_never_fired_by_a_later_claim(client):
    """The other order: the cancel commits first, so the claim changes no row and
    nothing reaches execution."""
    from app.models.device_config_apply_job import DeviceConfigApplyJob  # noqa: PLC0415
    from app.services.apply_scheduler import fire_job  # noqa: PLC0415

    _, job_id = await _schedule_job(client)
    async with TestSessionLocal() as sched_session:
        # The scheduler read the row while it was still pending.
        job = await sched_session.get(DeviceConfigApplyJob, uuid.UUID(job_id))
        resp = await client.delete(f"/apply-jobs/{job_id}")
        assert resp.status_code == 204
        post = AsyncMock(return_value=("success", None, None))
        with patch("app.services.apply_scheduler._post_internal_execute", new=post):
            await fire_job(sched_session, job, client=None)
    post.assert_not_awaited()
    assert await _job_status(job_id) == "cancelled"


@pytest.mark.asyncio
async def test_a_cancel_answered_204_stays_cancelled_when_the_claim_then_raises(client):
    """Issue #1834: the scheduler has listed the job; the user cancels it (204); the
    scheduler's claim of it then raises. The crash write changes only a job running
    under this scheduler's claim, so the job still reads `cancelled`, with no error
    and no fire time, and nothing reached execution (CFG-STATE-4, CFG-STATE-8)."""
    from app.models.device_config_apply_job import DeviceConfigApplyJob  # noqa: PLC0415
    from app.services import apply_scheduler  # noqa: PLC0415
    from sqlalchemy.exc import OperationalError  # noqa: PLC0415
    from sqlalchemy.ext.asyncio import AsyncSession  # noqa: PLC0415
    from sqlalchemy.sql.dml import Update  # noqa: PLC0415

    _, job_id = await _schedule_job(client)
    listed = await apply_scheduler._list_due_job_ids(
        TestSessionLocal, datetime.now(timezone.utc) + timedelta(days=1)
    )
    assert listed == [uuid.UUID(job_id)]

    resp = await client.delete(f"/apply-jobs/{job_id}")
    assert resp.status_code == 204

    real_execute = AsyncSession.execute
    raised: list[bool] = []

    async def claim_raises(self, statement, *args, **kwargs):
        # The first job write after the cancel is the claim: it raises.
        if (
            isinstance(statement, Update)
            and statement.table.name == DeviceConfigApplyJob.__tablename__
            and not raised
        ):
            raised.append(True)
            raise OperationalError("UPDATE device_config_apply_jobs", {}, Exception("lost"))
        return await real_execute(self, statement, *args, **kwargs)

    post = AsyncMock(return_value=("success", None, None))
    with (
        patch.object(AsyncSession, "execute", claim_raises),
        patch("app.services.apply_scheduler._post_internal_execute", new=post),
    ):
        await apply_scheduler._fire_jobs(TestSessionLocal, listed, client=None)

    assert raised == [True]
    post.assert_not_awaited()
    read = await client.get(f"/apply-jobs/{job_id}")
    assert read.status_code == 200
    body = read.json()
    assert (body["status"], body["error"], body["fired_at"]) == ("cancelled", None, None)


# ---- one success rule for both apply paths (issue #1094) ----


def _apply_client_answering(status_code: int, body):
    class FakeResponse:
        def __init__(self):
            self.status_code = status_code
            self.text = ""

        def json(self, **_kwargs):
            return body

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json, headers=None):
            return FakeResponse()

    return lambda **kw: FakeClient()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "run_id", "error"),
    [
        (
            {"id": "55555555-5555-5555-5555-555555555555"},
            "55555555-5555-5555-5555-555555555555",
            "execution returned non-success status",
        ),
        (
            {"id": "55555555-5555-5555-5555-555555555555", "status": None},
            "55555555-5555-5555-5555-555555555555",
            "execution returned non-success status",
        ),
        (["SUCCESS"], None, "execution returned malformed JSON"),
        ("SUCCESS", None, "execution returned malformed JSON"),
    ],
)
async def test_immediate_apply_without_a_success_status_is_failed(client, body, run_id, error):
    """A 2xx with no run status, or JSON that is not an object, is never a success,
    and the pointer stays put (it used to default to success)."""
    device_id = await _create_device(client)
    v = await client.post(f"/devices/{device_id}/config-versions", json={"config": {"vlan": 3}})
    with patch("app.routers.device_configs.httpx.AsyncClient", _apply_client_answering(200, body)):
        resp = await client.post(
            f"/devices/{device_id}/config-versions/{v.json()['id']}/apply",
            headers={"Authorization": "Bearer t"},
        )
    assert resp.status_code == 200
    assert resp.json() == {
        "version_id": v.json()["id"],
        "run_id": run_id,
        "status": "failed",
        "error": error,
    }
    assert await _read_device_current_pointer(device_id) is None


@pytest.mark.asyncio
async def test_immediate_apply_relays_a_timeout_run_status(client):
    device_id = await _create_device(client)
    v = await client.post(f"/devices/{device_id}/config-versions", json={"config": {"vlan": 3}})
    body = {"id": str(uuid.uuid4()), "status": "TIMEOUT", "error": "driver timed out"}
    with patch("app.routers.device_configs.httpx.AsyncClient", _apply_client_answering(200, body)):
        resp = await client.post(
            f"/devices/{device_id}/config-versions/{v.json()['id']}/apply",
            headers={"Authorization": "Bearer t"},
        )
    assert resp.json()["status"] == "timeout"
    assert resp.json()["error"] == "driver timed out"
    assert await _read_device_current_pointer(device_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "core key switch",
        "Secret Lab SW1",
        "lab-sw password 7",
        "edge md5",
        "KEY",
        "community string rack 4",
        "r1",
    ],
)
async def test_refusal_for_a_device_name_with_a_credential_keyword_is_the_shared_text(client, name):
    """Inventory answers exactly the herd_common refusal; execution stores and
    answers the same text for the same refusal
    (services/execution/tests/test_config_refusal_text.py), so the two services
    never differ, whatever the device's name holds."""
    from herd_common.device_config import (
        ConfigValidationError,
        validate_device_config_with_schema,
    )

    tid = await _create_template(client)
    created = await client.post(
        "/devices",
        json={
            "name": name,
            "template_id": tid,
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "X"},
        },
    )
    assert created.status_code == 201, created.text
    device_id = created.json()["id"]
    with pytest.raises(ConfigValidationError) as direct:
        validate_device_config_with_schema(
            "Management", {"command": ""}, schema=_FRR_SCHEMA, role=name
        )
    with patch(
        "app.routers.device_configs.published_schema_for_device",
        new=AsyncMock(return_value=_FRR_SCHEMA),
    ):
        resp = await client.post(
            f"/devices/{device_id}/config-versions", json={"config": {"command": ""}}
        )
    assert resp.status_code == 422
    assert resp.json()["detail"] == str(direct.value)
    assert resp.json()["detail"] == (
        f"device {name!r}: config failed schema validation at command: "
        "must be at least 1 character long"
    )


# ---- scoping: every per-device and per-job query leaves other rows alone ----


@pytest.mark.asyncio
async def test_versions_are_numbered_listed_and_read_per_device(client):
    """CFG-VER-1, CFG-VER-5, CFG-VER-6, CFG-VER-14: a device's version numbers, its
    list, and its latest version count only its own versions. Device A has more
    versions than device B, so a read that crossed devices would show A's."""
    device_a = await _create_device(client)
    device_b = await _sibling_device(client, device_a)
    for i in range(3):
        resp = await client.post(
            f"/devices/{device_a}/config-versions", json={"config": {"vlan": 100 + i}}
        )
        assert resp.status_code == 201
    b_numbers = []
    for i in range(2):
        resp = await client.post(
            f"/devices/{device_b}/config-versions", json={"config": {"vlan": 200 + i}}
        )
        assert resp.status_code == 201
        b_numbers.append(resp.json()["version_number"])
    assert b_numbers == [1, 2]

    listing = (await client.get(f"/devices/{device_b}/config-versions")).json()
    assert listing["total"] == 2
    assert sorted((v["device_id"], v["version_number"]) for v in listing["items"]) == [
        (device_b, 1),
        (device_b, 2),
    ]

    latest = await client.get(
        f"/devices/{device_b}/config-versions/latest/internal",
        headers={"X-Internal-Token": "test-token"},
    )
    assert latest.status_code == 200
    assert (latest.json()["device_id"], latest.json()["version_number"]) == (device_b, 2)
    assert latest.json()["config"] == {"vlan": 201}


@pytest.mark.asyncio
async def test_cancel_changes_only_the_named_job(client):
    """CFG-STATE-3: a cancel sets the named job to cancelled and leaves every other
    pending job pending."""
    device_id, job_id = await _schedule_job(client)
    _, other_job_id = await _schedule_job(client, device_id)
    resp = await client.delete(f"/apply-jobs/{job_id}")
    assert resp.status_code == 204
    assert await _job_status(job_id) == "cancelled"
    assert await _job_status(other_job_id) == "pending"


# ---- a version of another device answers as an unknown version ----
#
# The inventory routes that take a device id and the id of a row a device owns are
# the five below, the diff taking two version ids. Every other route that names a
# port or an apply job takes that id alone, with no device id beside it, and no
# request body or import file carries the id of a version, a job, or a port.


async def _config_ledger() -> dict[str, list[dict]]:
    """Every column of every device, config version, and apply job row."""
    from app.models.device import Device  # noqa: PLC0415
    from app.models.device_config_apply_job import DeviceConfigApplyJob  # noqa: PLC0415
    from app.models.device_config_version import DeviceConfigVersion  # noqa: PLC0415
    from sqlalchemy import select  # noqa: PLC0415

    ledger = {}
    async with TestSessionLocal() as session:
        for model in (Device, DeviceConfigVersion, DeviceConfigApplyJob):
            rows = (await session.execute(select(model))).unique().scalars().all()
            columns = [c.key for c in model.__table__.columns]
            ledger[model.__tablename__] = sorted(
                ({c: getattr(row, c) for c in columns} for row in rows),
                key=lambda r: str(r["id"]),
            )
    return ledger


_VERSION_PATH = "/devices/{device}/config-versions/{version}"
_DIFF_PATH = "/devices/{device}/config-versions/diff?from={a}&to={b}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "body", "own_status"),
    [
        pytest.param("GET", _VERSION_PATH, None, 200, id="read"),
        pytest.param(
            "GET",
            _DIFF_PATH.format(device="{device}", a="{version}", b="{own}"),
            None,
            200,
            id="diff-from",
        ),
        pytest.param(
            "GET",
            _DIFF_PATH.format(device="{device}", a="{own}", b="{version}"),
            None,
            200,
            id="diff-to",
        ),
        pytest.param("POST", _VERSION_PATH + "/restore", {}, 201, id="restore"),
        pytest.param("POST", _VERSION_PATH + "/apply", None, 200, id="apply"),
        pytest.param("POST", _VERSION_PATH + "/schedule", "schedule", 201, id="schedule"),
    ],
)
async def test_a_version_of_another_device_answers_as_an_unknown_version(
    client, method, path, body, own_status
):
    """CFG-AUTH-8, CFG-VER-7, CFG-VER-8: a route that takes a device id and a config
    version id answers a version of another device exactly as an unknown version id,
    404 `Config version not found`, and changes no device, version, or apply-job row
    of either device and calls execution never. The same version under its own device
    is answered, so the 404 is about which device the version belongs to."""
    device = await _create_device(client)
    sibling = await _sibling_device(client, device)
    own = (
        await client.post(f"/devices/{device}/config-versions", json={"config": {"vlan": 1}})
    ).json()["id"]
    foreign = (
        await client.post(f"/devices/{sibling}/config-versions", json={"config": {"vlan": 2}})
    ).json()["id"]
    # A pending job on each device, so a write to either device's jobs would show.
    await _schedule_job(client, device)
    await _schedule_job(client, sibling)

    async def call(device_id: str, version_id: str, own_id: str):
        url = path.format(device=device_id, version=version_id, own=own_id)
        if method == "GET":
            return await client.get(url)
        json = {"scheduled_for": _future()} if body == "schedule" else body
        return await client.post(url, json=json, headers={"Authorization": "Bearer t"})

    executed: list[dict] = []

    class RecordingClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json, headers=None):
            executed.append(json)
            return Response(200, json={"id": str(uuid.uuid4()), "status": "SUCCESS"})

    before = await _config_ledger()
    with (
        patch("app.routers.device_configs.httpx.AsyncClient", lambda **kw: RecordingClient()),
        patch(
            "app.routers.device_configs.published_schema_for_device",
            new=AsyncMock(return_value=None),
        ) as schema_read,
    ):
        crossed = await call(device, foreign, own)
        unknown = await call(device, str(uuid.uuid4()), own)
        assert (crossed.status_code, crossed.json()) == (
            404,
            {"detail": "Config version not found"},
        )
        assert (unknown.status_code, unknown.json()) == (crossed.status_code, crossed.json())
        assert await _config_ledger() == before
        assert executed == []
        schema_read.assert_not_awaited()

        answered = await call(sibling, foreign, foreign)
    assert answered.status_code == own_status, answered.text


# --- A published schema the library cannot judge with (CFG-SCHEMA-5, issue #1923) ---
#
# Execution's config-schema answer is served through the real
# `published_schema_for_device` (its httpx client routed through a MockTransport,
# the idiom of test_published_schema.py), so the whole create path runs: the fetch,
# the validator, the fallback. The client answers a raised error as the 500 a real
# server would, which is what a cyclic `$ref` (RecursionError) or a pattern the schema
# check cannot compile (OverflowError) answered before the fix.

_UNJUDGEABLE_MARKER = "drv-marker-71aa"

_UNJUDGEABLE_SCHEMAS = {
    "ref-to-root": {"title": _UNJUDGEABLE_MARKER, "$ref": "#"},
    "allof-ref-to-root": {"title": _UNJUDGEABLE_MARKER, "allOf": [{"$ref": "#"}]},
    "defs-a-to-b-to-a": {
        "title": _UNJUDGEABLE_MARKER,
        "$defs": {"a": {"$ref": "#/$defs/b"}, "b": {"$ref": "#/$defs/a"}},
        "$ref": "#/$defs/a",
    },
    "ref-to-a-missing-target": {"title": _UNJUDGEABLE_MARKER, "$ref": "#/$defs/missing"},
    "ref-to-a-list": {"title": _UNJUDGEABLE_MARKER, "required": ["x"], "$ref": "#/required"},
    # Under `dependencies`, which only the schema check reads; it tests the pattern
    # with RE2.
    "pattern-outside-the-syntax-under-dependencies": {
        "title": _UNJUDGEABLE_MARKER,
        "dependencies": {"hostname": {"pattern": "(a)\\1"}},
    },
    # Past the step budget for every config (PUBLISHED_SCHEMA_STEP_BUDGET): 15 levels
    # of `allOf` over two `$ref`s to the next level, which makes no error.
    "past-the-step-budget": {
        "title": _UNJUDGEABLE_MARKER,
        "$defs": {
            **{
                f"d{i}": {"allOf": [{"$ref": f"#/$defs/d{i + 1}"}, {"$ref": f"#/$defs/d{i + 1}"}]}
                for i in range(15)
            },
            "d15": {},
        },
        "$ref": "#/$defs/d0",
    },
    # Past the cap on errors for every config (PUBLISHED_SCHEMA_MAX_ERRORS): 15 levels
    # of `anyOf` over two `$ref`s to the next level, each leaf refusing the config.
    "past-the-error-cap": {
        "title": _UNJUDGEABLE_MARKER,
        "$defs": {
            **{
                f"d{i}": {"anyOf": [{"$ref": f"#/$defs/d{i + 1}"}, {"$ref": f"#/$defs/d{i + 1}"}]}
                for i in range(15)
            },
            "d15": {"type": "string"},
        },
        "$ref": "#/$defs/d0",
    },
    "pattern-outside-the-syntax": {
        "title": _UNJUDGEABLE_MARKER,
        "properties": {"hostname": {"type": "string", "pattern": "(a)\\1"}},
    },
    "patterns-past-the-limit": {
        "title": _UNJUDGEABLE_MARKER,
        "patternProperties": {f"{c}{{996}}": {} for c in "abcdefghijklmnopqrstu"},
    },
}
# The fixed text each shape falls back with. The class is pinned only where HERD's own
# rule names it (CFG-SCHEMA-5): a RecursionError for a cyclic `$ref`. Elsewhere the
# library picks the class, so None means "a bare class name", whichever.
_UNJUDGEABLE_TEXT = {
    "ref-to-root": "published schema could not judge the config (RecursionError)",
    "allof-ref-to-root": "published schema could not judge the config (RecursionError)",
    "defs-a-to-b-to-a": "published schema could not judge the config (RecursionError)",
    "ref-to-a-missing-target": None,
    "ref-to-a-list": None,
    "pattern-outside-the-syntax-under-dependencies": (
        "published schema uses a pattern outside the supported syntax"
    ),
    "past-the-step-budget": "published schema could not judge the config within 400000 steps",
    "past-the-error-cap": "published schema could not judge the config within 16384 errors",
    "pattern-outside-the-syntax": "published schema uses a pattern outside the supported syntax",
    "patterns-past-the-limit": (
        "published schema's patterns compile to more than 20000 instructions"
    ),
}
_COULD_NOT_JUDGE_A_CLASS = re.compile(
    r"published schema could not judge the config \([A-Za-z_][A-Za-z0-9_]*\)"
)
_FALLBACK_LINE = re.compile(
    r"Driver-published schema for device (?P<name>.+) is unusable "
    r"\((?P<text>.*)\); falling back to the registry"
)


def _fallback_texts(records, name: str) -> list[str]:
    """The PublishedSchemaError text of each fallback WARNING for device `name`."""
    texts = []
    for record in records:
        match = _FALLBACK_LINE.fullmatch(record.getMessage())
        if match is not None:
            assert (record.levelname, match["name"]) == ("WARNING", name)
            texts.append(match["text"])
    return texts


def _assert_fallback_text(text: str, shape: str) -> None:
    exact = _UNJUDGEABLE_TEXT[shape]
    if exact is not None:
        assert text == exact
    else:
        assert _COULD_NOT_JUDGE_A_CLASS.fullmatch(text), text
    assert _UNJUDGEABLE_MARKER not in text


@pytest.fixture
async def answering_client():
    """The admin client, but a raised error is answered as a 500, as a server would."""
    from app.services import published_schema

    published_schema._invalidate_memo()
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = override_admin
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()
    published_schema._invalidate_memo()


def _execution_publishes(monkeypatch, schema: dict) -> list[str]:
    """Execution's internal config-schema route answers `schema` for every driver."""
    import httpx

    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(200, json={"has_schema": True, "schema": schema})

    real_client = httpx.AsyncClient

    class Routed(real_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("app.services.published_schema.httpx.AsyncClient", Routed)
    return asked


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", list(_UNJUDGEABLE_SCHEMAS))
async def test_create_with_an_unjudgeable_published_schema_is_judged_by_the_registry(
    answering_client, monkeypatch, caplog, shape
):
    """The write answers what the registry answers: 201 for a config the registry
    takes, its 422 for one it refuses, never a 500. One WARNING names the failure's
    class only; nothing the driver wrote reaches an answer or a log line."""
    client = answering_client
    device_id = await _create_device(client)
    name = (await client.get(f"/devices/{device_id}")).json()["name"]
    asked = _execution_publishes(monkeypatch, _UNJUDGEABLE_SCHEMAS[shape])

    with caplog.at_level("WARNING"):
        taken = await client.post(
            f"/devices/{device_id}/config-versions", json={"config": {"vlan": 10}}
        )
        refused = await client.post(
            f"/devices/{device_id}/config-versions", json={"config": {"bogus": 1}}
        )

    assert asked, "the published schema was never read"
    assert taken.status_code == 201, taken.text
    assert taken.json()["config"] == {"vlan": 10}
    assert (refused.status_code, refused.json()) == (
        422,
        {
            "detail": f"device '{name}': config failed schema validation at the top level: "
            "does not allow the field 'bogus'"
        },
    )
    fallbacks = _fallback_texts(caplog.records, name)
    assert len(fallbacks) == 2, fallbacks
    for text in fallbacks:
        _assert_fallback_text(text, shape)
    assert _UNJUDGEABLE_MARKER not in taken.text + refused.text
    assert _UNJUDGEABLE_MARKER not in _log_text(caplog.records)
    versions = await client.get(f"/devices/{device_id}/config-versions")
    assert versions.json()["total"] == 1


@pytest.mark.asyncio
async def test_create_is_judged_by_a_schema_at_the_object_bound_with_keyword_named_data(
    answering_client, monkeypatch, caplog
):
    """CFG-SCHEMA-16 through the write: a published schema of exactly 200 objects whose
    `default` holds booleans and lists under keys named after subschema keywords is the
    schema that judges. `bogus`, which the registry refuses, is taken, and `vlan`, which
    the registry takes, is refused by the schema's own rule, with no fallback WARNING."""
    data = {"not": True, "allOf": [True, False], "properties": {"a": True, "b": []}}
    schema = {
        "type": "object",
        "properties": {"bogus": {"type": "integer"}, "vlan": {"type": "string", "default": data}},
        "x-objects": [{} for _ in range(194)],
    }
    assert json.dumps(schema).count("{") == 200
    client = answering_client
    device_id = await _create_device(client)
    name = (await client.get(f"/devices/{device_id}")).json()["name"]
    asked = _execution_publishes(monkeypatch, schema)

    with caplog.at_level("WARNING"):
        taken = await client.post(
            f"/devices/{device_id}/config-versions", json={"config": {"bogus": 1}}
        )
        refused = await client.post(
            f"/devices/{device_id}/config-versions", json={"config": {"vlan": 10}}
        )

    assert asked, "the published schema was never read"
    assert taken.status_code == 201, taken.text
    assert (refused.status_code, refused.json()) == (
        422,
        {
            "detail": f"device '{name}': config failed schema validation at vlan: "
            "must be of type string"
        },
    )
    assert _fallback_texts(caplog.records, name) == []
    assert "past a published schema's bounds" not in _log_text(caplog.records)


@pytest.mark.asyncio
async def test_restore_with_a_cyclic_published_schema_is_judged_by_the_registry(
    answering_client, monkeypatch, caplog
):
    """The restore re-validates through the same helper, so it falls back the same way:
    its own fallback WARNING, logged by the restore itself, proves it re-validated."""
    client = answering_client
    device_id = await _create_device(client)
    name = (await client.get(f"/devices/{device_id}")).json()["name"]
    _execution_publishes(monkeypatch, _UNJUDGEABLE_SCHEMAS["ref-to-root"])
    created = await client.post(
        f"/devices/{device_id}/config-versions", json={"config": {"vlan": 10}}
    )
    assert created.status_code == 201, created.text
    caplog.clear()
    with caplog.at_level("WARNING"):
        restored = await client.post(
            f"/devices/{device_id}/config-versions/{created.json()['id']}/restore", json={}
        )
    assert restored.status_code == 201, restored.text
    assert restored.json()["config"] == {"vlan": 10}
    assert _fallback_texts(caplog.records, name) == [
        "published schema could not judge the config (RecursionError)"
    ]


@pytest.mark.asyncio
async def test_restore_with_a_published_schema_past_the_step_budget_is_judged_by_the_registry(
    answering_client, monkeypatch, caplog
):
    """CFG-SCHEMA-15 on the restore: the stored config is judged again, the published
    schema spends its budget, and the registry takes the config."""
    client = answering_client
    device_id = await _create_device(client)
    name = (await client.get(f"/devices/{device_id}")).json()["name"]
    _execution_publishes(monkeypatch, _UNJUDGEABLE_SCHEMAS["past-the-step-budget"])
    created = await client.post(
        f"/devices/{device_id}/config-versions", json={"config": {"vlan": 10}}
    )
    assert created.status_code == 201, created.text
    caplog.clear()
    with caplog.at_level("WARNING"):
        restored = await client.post(
            f"/devices/{device_id}/config-versions/{created.json()['id']}/restore", json={}
        )
    assert restored.status_code == 201, restored.text
    assert restored.json()["config"] == {"vlan": 10}
    assert _fallback_texts(caplog.records, name) == [
        "published schema could not judge the config within 400000 steps"
    ]
    assert _UNJUDGEABLE_MARKER not in _log_text(caplog.records)


class _JumpingClock:
    """A processor-time clock three seconds later at each read: every judgment that
    reads it after its deadline is past the two-second ceiling."""

    def __init__(self) -> None:
        self.reads = 0

    def __call__(self) -> float:
        self.reads += 1
        return 3.0 * self.reads


@pytest.mark.asyncio
async def test_create_past_the_processor_time_ceiling_is_judged_by_the_registry(
    answering_client, monkeypatch, caplog
):
    """CFG-SCHEMA-15's ceiling, through the route: a judgment that reads its clock past
    the ceiling ends as a spent budget does, with its own fixed text, and the registry
    judges the config (it takes `vlan` 10 and refuses 0)."""
    from herd_common import device_config

    client = answering_client
    device_id = await _create_device(client)
    name = (await client.get(f"/devices/{device_id}")).json()["name"]
    # More than 256 steps for any config: the clock is read again past 256.
    _execution_publishes(
        monkeypatch,
        {
            "title": _UNJUDGEABLE_MARKER,
            "not": {"anyOf": [{"enum": list(range(200))}, {"enum": list(range(200, 400))}]},
        },
    )
    clock = _JumpingClock()
    monkeypatch.setattr(device_config, "_cpu_clock", clock)
    with caplog.at_level("WARNING"):
        taken = await client.post(
            f"/devices/{device_id}/config-versions", json={"config": {"vlan": 10}}
        )
        refused = await client.post(
            f"/devices/{device_id}/config-versions", json={"config": {"vlan": 0}}
        )
    assert taken.status_code == 201, taken.text
    assert refused.status_code == 422, refused.text
    assert clock.reads >= 4
    assert _fallback_texts(caplog.records, name) == 2 * [
        "published schema could not judge the config within 2000 milliseconds of processor time"
    ]
    assert _UNJUDGEABLE_MARKER not in _log_text(caplog.records) + taken.text + refused.text


@pytest.mark.asyncio
async def test_create_past_the_read_ceiling_is_judged_by_the_registry(
    answering_client, monkeypatch, caplog
):
    """CFG-SCHEMA-15's read ceiling, through the route: a read whose clock passes one
    second of processor time makes the schema unusable with its own fixed text, and
    the registry judges every config (it takes `vlan` 10 and refuses the field
    `bogus`, which the published schema allows); the refusal is the read's answer for
    that schema, so the second config logs the same text."""
    from herd_common import device_config

    client = answering_client
    device_id = await _create_device(client)
    name = (await client.get(f"/devices/{device_id}")).json()["name"]
    _execution_publishes(
        monkeypatch,
        {"title": _UNJUDGEABLE_MARKER + " read", "properties": {"vlan": {"type": "integer"}}},
    )
    clock = _JumpingClock()
    monkeypatch.setattr(device_config, "_read_cpu_clock", clock)
    with caplog.at_level("WARNING"):
        taken = await client.post(
            f"/devices/{device_id}/config-versions", json={"config": {"vlan": 10}}
        )
        refused = await client.post(
            f"/devices/{device_id}/config-versions", json={"config": {"bogus": 1}}
        )
    assert taken.status_code == 201, taken.text
    assert refused.status_code == 422, refused.text
    assert clock.reads == 2
    assert _fallback_texts(caplog.records, name) == 2 * [
        "published schema could not be read within 1000 milliseconds of processor time"
    ]
    assert _UNJUDGEABLE_MARKER not in _log_text(caplog.records) + taken.text + refused.text


@pytest.mark.asyncio
async def test_create_with_a_match_past_the_cap_is_judged_by_the_registry(
    answering_client, monkeypatch, caplog
):
    """CFG-SCHEMA-15's per-match cap, through the route: a `hostname` whose one match
    would cost more than 32,768 steps ends the judgment before the match runs, and the
    registry judges the config (it refuses a hostname past 128 characters); a short
    hostname is judged by the published schema."""
    client = answering_client
    device_id = await _create_device(client)
    name = (await client.get(f"/devices/{device_id}")).json()["name"]
    _execution_publishes(
        monkeypatch,
        {
            "title": _UNJUDGEABLE_MARKER,
            "properties": {"hostname": {"type": "string", "pattern": "^[a-z]{0,1000}$"}},
        },
    )
    with caplog.at_level("WARNING"):
        judged = await client.post(
            f"/devices/{device_id}/config-versions", json={"config": {"hostname": "abc"}}
        )
        assert _fallback_texts(caplog.records, name) == []
        long = await client.post(
            f"/devices/{device_id}/config-versions", json={"config": {"hostname": "a" * 5000}}
        )
    assert judged.status_code == 201, judged.text
    assert long.status_code == 422, long.text
    assert _fallback_texts(caplog.records, name) == [
        "published schema could not judge the config within 32768 steps for one pattern match"
    ]
    assert _UNJUDGEABLE_MARKER not in _log_text(caplog.records) + long.text


@pytest.mark.asyncio
async def test_a_self_referencing_published_schema_judges_a_config_at_the_bound(
    answering_client, monkeypatch
):
    """A healthy recursive schema still judges, through the route, a config as deep as
    the route takes (63 levels), and it is the published schema that judged: the
    registry refuses the field `a`."""
    client = answering_client
    device_id = await _create_device(client)
    _execution_publishes(
        monkeypatch,
        {"type": "object", "properties": {"a": {"$ref": "#"}}, "additionalProperties": False},
    )
    config: dict = {}
    for _ in range(62):
        config = {"a": config}
    taken = await client.post(f"/devices/{device_id}/config-versions", json={"config": config})
    assert taken.status_code == 201, taken.text
    refused = await client.post(
        f"/devices/{device_id}/config-versions", json={"config": {"a": {"b": 1}}}
    )
    assert refused.status_code == 422
    assert refused.json()["detail"].endswith("at a: does not allow the field 'b'")


@pytest.mark.asyncio
async def test_the_published_schema_fallback_is_decided_per_config(
    answering_client, monkeypatch, caplog
):
    """CFG-SCHEMA-5: the library runs only what a config reaches. A config holding only
    the healthy property is judged by the published schema (its pattern refuses it,
    which the registry would not); the same config plus the property behind a `$ref`
    to a missing target is judged by the registry, which takes it."""
    client = answering_client
    device_id = await _create_device(client)
    name = (await client.get(f"/devices/{device_id}")).json()["name"]
    _execution_publishes(
        monkeypatch,
        {
            "title": _UNJUDGEABLE_MARKER,
            "properties": {
                "hostname": {"type": "string", "pattern": "^[a-z]+$"},
                "description": {"$ref": "#/$defs/missing"},
            },
        },
    )

    with caplog.at_level("WARNING"):
        judged_by_published = await client.post(
            f"/devices/{device_id}/config-versions", json={"config": {"hostname": "R1"}}
        )
        assert _fallback_texts(caplog.records, name) == []
        judged_by_registry = await client.post(
            f"/devices/{device_id}/config-versions",
            json={"config": {"hostname": "R1", "description": "edge"}},
        )

    assert (judged_by_published.status_code, judged_by_published.json()) == (
        422,
        {
            "detail": f"device '{name}': config failed schema validation at hostname: "
            "must match the schema's pattern"
        },
    )
    assert judged_by_registry.status_code == 201, judged_by_registry.text
    assert judged_by_registry.json()["config"] == {"hostname": "R1", "description": "edge"}
    fallbacks = _fallback_texts(caplog.records, name)
    assert len(fallbacks) == 1, fallbacks
    assert _COULD_NOT_JUDGE_A_CLASS.fullmatch(fallbacks[0]), fallbacks[0]


# ---- the listing answers the current pointer (issue #2070, CFG-VER-17) ----


class _ExecutionAnswering:
    """An httpx.AsyncClient stand-in whose every POST answers `status` as the run's."""

    def __init__(self, status: str = "SUCCESS"):
        self._status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None, headers=None, timeout=None):
        return Response(201, json={"id": str(uuid.uuid4()), "status": self._status})


async def _apply_now(client, device_id: str, version_id: str, status: str = "SUCCESS"):
    with patch(
        "app.routers.device_configs.httpx.AsyncClient",
        lambda **kw: _ExecutionAnswering(status),
    ):
        resp = await client.post(
            f"/devices/{device_id}/config-versions/{version_id}/apply",
            headers={"Authorization": "Bearer t"},
        )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _listed_pointer(client, device_id: str, **params) -> object:
    resp = await client.get(f"/devices/{device_id}/config-versions", params=params)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "current_config_version_id" in body
    return body["current_config_version_id"]


@pytest.mark.asyncio
async def test_the_listing_answers_null_while_no_version_was_ever_applied(client):
    device_id, _, _ = await _seed_device_with_two_versions(client)
    assert await _listed_pointer(client, device_id) is None


@pytest.mark.asyncio
async def test_the_listing_answers_null_for_a_device_with_no_versions(client):
    device_id = await _create_device(client)
    resp = await client.get(f"/devices/{device_id}/config-versions")
    assert resp.json() == {
        "items": [],
        "total": 0,
        "skip": 0,
        "limit": 50,
        "current_config_version_id": None,
    }


@pytest.mark.asyncio
async def test_the_listing_names_the_applied_version_not_the_newest(client):
    device_id, v1, v2 = await _seed_device_with_two_versions(client)
    assert (await _apply_now(client, device_id, v1))["status"] == "success"
    # v2 is newer and was never applied: the pointer stays on v1, on every page.
    assert await _listed_pointer(client, device_id) == v1
    assert await _listed_pointer(client, device_id, limit=1) == v1
    assert await _listed_pointer(client, device_id, skip=5, limit=1) == v1
    v3 = await client.post(f"/devices/{device_id}/config-versions", json={"config": {"vlan": 3}})
    assert await _listed_pointer(client, device_id) == v1
    assert (await _apply_now(client, device_id, v3.json()["id"]))["status"] == "success"
    assert await _listed_pointer(client, device_id) == v3.json()["id"]
    assert v2 != v1


@pytest.mark.asyncio
async def test_a_failed_apply_leaves_the_listed_pointer_where_it_was(client):
    device_id, v1, v2 = await _seed_device_with_two_versions(client)
    await _apply_now(client, device_id, v1)
    assert (await _apply_now(client, device_id, v2, status="FAILED"))["status"] == "failed"
    assert await _listed_pointer(client, device_id) == v1


@pytest.mark.asyncio
@pytest.mark.parametrize(("dry_run", "moves"), [(True, False), (False, True)])
async def test_a_scheduled_dry_run_never_moves_the_listed_pointer(
    client, monkeypatch, dry_run, moves
):
    from app.models.device_config_apply_job import DeviceConfigApplyJob  # noqa: PLC0415
    from app.models.driver_package import DriverPackage  # noqa: PLC0415
    from app.services import apply_scheduler  # noqa: PLC0415
    from sqlalchemy import update  # noqa: PLC0415

    device_id, v1, _ = await _seed_device_with_two_versions(client)
    # A dry run is scheduled only for a driver that says it supports one.
    async with TestSessionLocal() as db:
        await db.execute(update(DriverPackage).values(supports_dry_run=True))
        await db.commit()
    sched = await client.post(
        f"/devices/{device_id}/config-versions/{v1}/schedule",
        json={"scheduled_for": _future(120), "dry_run": dry_run},
    )
    assert sched.status_code == 201, sched.text

    async def _authorized(job):
        return True

    monkeypatch.setattr(apply_scheduler, "_creator_still_authorized", _authorized)
    async with TestSessionLocal() as db:
        job = await db.get(DeviceConfigApplyJob, uuid.UUID(sched.json()["id"]))
        await apply_scheduler.fire_job(db, job, _ExecutionAnswering("SUCCESS"))
        await db.refresh(job)
        assert job.status == "success"
    assert await _listed_pointer(client, device_id) == (v1 if moves else None)


@pytest.mark.asyncio
async def test_a_user_who_cannot_see_the_device_gets_no_pointer():
    app.dependency_overrides[get_db] = override_get_db
    try:
        app.dependency_overrides[get_current_user_payload] = override_admin
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            device_id, v1, _ = await _seed_device_with_two_versions(ac)
            await _apply_now(ac, device_id, v1)

        app.dependency_overrides[get_current_user_payload] = override_user
        for visible, status in ((set(), 404), ({uuid.UUID(device_id)}, 200)):
            with patch(
                "app.services.device_visibility._resolve_visible_device_ids",
                new=AsyncMock(return_value=visible),
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as ac:
                    resp = await ac.get(f"/devices/{device_id}/config-versions")
            assert resp.status_code == status
            if status == 404:
                assert resp.json() == {"detail": "Device not found"}
            else:
                assert resp.json()["current_config_version_id"] == v1
    finally:
        app.dependency_overrides.clear()
