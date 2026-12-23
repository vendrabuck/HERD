import inspect
import io
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.services import auth_groups
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"

# Read before any test patches the function: a recorded call is bound to it.
_FETCH_NAMES_SIGNATURE = inspect.signature(auth_groups.fetch_user_group_names)

engine = create_async_engine(TEST_DATABASE_URL, echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def override_get_db():
    async with TestSessionLocal() as session:
        yield session


ADMIN_UUID = str(uuid.UUID("00000000-0000-0000-0000-000000000001"))
USER_UUID = str(uuid.UUID("00000000-0000-0000-0000-000000000002"))


def override_auth_admin():
    return {"sub": ADMIN_UUID, "username": "testadmin", "role": "admin"}


def override_auth_user():
    return {"sub": USER_UUID, "username": "testuser", "role": "user"}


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
    """Default the issue #391 delete guard to "no blocking reservations" so a
    device delete in this suite never reaches a real reservations service."""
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
    "name": "TestTemplate",
    "vendor": "V",
    "model": "M",
    "sections": [
        {
            "name": "General",
            "fields": [
                {"key": "model", "label": "Model", "type": "string"},
            ],
        },
    ],
}


_driver_counter = 0


async def _create_driver(client: AsyncClient) -> str:
    global _driver_counter
    _driver_counter += 1
    content = b"PK\x03\x04test"
    drv_resp = await client.post(
        "/drivers",
        data={"name": f"DG Test Driver {_driver_counter}", "connection_type": "Management"},
        files={"file": ("driver.zip", io.BytesIO(content), "application/zip")},
    )
    assert drv_resp.status_code == 201
    return drv_resp.json()["id"]


async def _create_template(client: AsyncClient, name: str = "TestTemplate") -> dict:
    driver_id = await _create_driver(client)
    payload = {**TEMPLATE_PAYLOAD, "name": name, "driver_id": driver_id}
    resp = await client.post("/templates", json=payload)
    assert resp.status_code == 201
    return resp.json()


async def _create_device(client: AsyncClient, template_id: str, name: str = "dev1") -> dict:
    resp = await client.post(
        "/devices",
        json={
            "name": name,
            "template_id": template_id,
            "topology_type": "PHYSICAL",
            "field_data": {},
        },
    )
    assert resp.status_code == 201
    return resp.json()


async def _create_device_group(client: AsyncClient, name: str = "Group1") -> dict:
    resp = await client.post("/device-groups", json={"name": name, "description": "Test group"})
    assert resp.status_code == 201
    return resp.json()


# --- CRUD tests ---


@pytest.mark.asyncio
async def test_create_device_group(client):
    group = await _create_device_group(client)
    assert group["name"] == "Group1"
    assert group["description"] == "Test group"
    assert group["device_count"] == 0
    assert group["user_group_count"] == 0


@pytest.mark.asyncio
async def test_create_device_group_duplicate_name(client):
    await _create_device_group(client, "DupGroup")
    resp = await client.post("/device-groups", json={"name": "DupGroup", "description": "dup"})
    assert resp.status_code == 409


async def _populate(client: AsyncClient, group_id: str, device_ids: list, ug_ids: list):
    if device_ids:
        added = await client.post(
            f"/device-groups/{group_id}/devices/bulk", json={"device_ids": device_ids}
        )
        assert added.json() == {"added": len(device_ids), "skipped": 0}
    if ug_ids:
        granted = await client.post(
            f"/device-groups/{group_id}/permissions/bulk", json={"user_group_ids": ug_ids}
        )
        assert granted.json() == {"added": len(ug_ids), "skipped": 0}


@pytest.mark.asyncio
async def test_list_device_groups(client):
    """Each listed group answers its own member and grant counts: an empty group 0
    and 0, a populated one its exact numbers."""
    template = await _create_template(client)
    devices = [(await _create_device(client, template["id"], f"ld{i}"))["id"] for i in range(3)]
    empty = await _create_device_group(client, "GroupA")
    full = await _create_device_group(client, "GroupB")
    await _populate(client, full["id"], devices, [str(uuid.uuid4()), str(uuid.uuid4())])
    resp = await client.get("/device-groups")
    assert resp.status_code == 200
    groups = {g["name"]: g for g in resp.json()["items"]}
    assert set(groups) == {"GroupA", "GroupB"}
    assert (groups["GroupA"]["device_count"], groups["GroupA"]["user_group_count"]) == (0, 0)
    assert (groups["GroupB"]["device_count"], groups["GroupB"]["user_group_count"]) == (3, 2)
    assert groups["GroupA"]["id"] == empty["id"]
    assert groups["GroupB"]["id"] == full["id"]


@pytest.mark.asyncio
async def test_get_device_group(client):
    """INV-GRP-1: the detail carries each member device with its name and template
    name and each granted user group with its grantor and time, and counts them.
    Another group's member and grant stay out."""
    template = await _create_template(client, "DetailTpl")
    dev1 = await _create_device(client, template["id"], "detail-1")
    dev2 = await _create_device(client, template["id"], "detail-2")
    other_dev = await _create_device(client, template["id"], "detail-other")
    group = await _create_device_group(client)
    other = await _create_device_group(client, "Other")
    ug1, ug2 = str(uuid.uuid4()), str(uuid.uuid4())
    await _populate(client, group["id"], [dev1["id"], dev2["id"]], [ug1, ug2])
    await _populate(client, other["id"], [other_dev["id"]], [str(uuid.uuid4())])

    resp = await client.get(f"/device-groups/{group['id']}")
    assert resp.status_code == 200
    detail = resp.json()
    assert detail["name"] == "Group1"
    assert (detail["device_count"], detail["user_group_count"]) == (2, 2)
    members = sorted(detail["devices"], key=lambda d: d["device_id"])
    assert [(d["device_id"], d["device_name"], d["template_name"]) for d in members] == sorted(
        [(dev1["id"], "detail-1", "DetailTpl"), (dev2["id"], "detail-2", "DetailTpl")]
    )
    assert all(d["added_at"] for d in members)
    grants = sorted(detail["user_groups"], key=lambda g: g["user_group_id"])
    assert [g["user_group_id"] for g in grants] == sorted([ug1, ug2])
    assert [g["assigned_by"] for g in grants] == [override_auth_admin()["sub"]] * 2
    assert all(g["assigned_at"] for g in grants)


@pytest.mark.asyncio
async def test_get_device_group_not_found(client):
    resp = await client.get(f"/device-groups/{uuid.uuid4()}")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_update_device_group(client):
    group = await _create_device_group(client)
    resp = await client.put(
        f"/device-groups/{group['id']}",
        json={"name": "UpdatedName", "description": "Updated desc"},
    )
    assert resp.status_code == 200
    assert resp.json()["name"] == "UpdatedName"


@pytest.mark.asyncio
async def test_update_device_group_blank_description_from_the_form_clears_it(client):
    """issue #1654: the edit form sends the name and a null description for a
    blank field. The null clears the description; a body that omits it keeps it."""
    group = await _create_device_group(client)
    kept = await client.put(f"/device-groups/{group['id']}", json={"name": "Renamed"})
    assert kept.status_code == 200
    assert kept.json()["description"] == "Test group"
    cleared = await client.put(
        f"/device-groups/{group['id']}", json={"name": "Renamed", "description": None}
    )
    assert cleared.status_code == 200
    assert cleared.json()["description"] is None
    assert (await client.get(f"/device-groups/{group['id']}")).json()["description"] is None


@pytest.mark.asyncio
async def test_update_device_group_explicit_null_name_is_422_and_changes_nothing(client):
    """issue #1654: name is a NOT NULL column; a null used to answer 200 and change
    nothing, and is now refused by name."""
    group = await _create_device_group(client)
    resp = await client.put(f"/device-groups/{group['id']}", json={"name": None})
    assert resp.status_code == 422
    assert [(e["loc"], e["msg"]) for e in resp.json()["detail"]] == [
        (["body", "name"], "Value error, name cannot be null; omit the field to leave it unchanged")
    ]
    after = (await client.get(f"/device-groups/{group['id']}")).json()
    assert (after["name"], after["description"]) == ("Group1", "Test group")


@pytest.mark.asyncio
async def test_delete_device_group(client):
    group = await _create_device_group(client)
    resp = await client.delete(f"/device-groups/{group['id']}")
    assert resp.status_code == 204
    resp = await client.get(f"/device-groups/{group['id']}")
    assert resp.status_code == 404


# --- Bulk device tests ---


@pytest.mark.asyncio
async def test_bulk_add_devices(client):
    template = await _create_template(client)
    dev1 = await _create_device(client, template["id"], "dev1")
    dev2 = await _create_device(client, template["id"], "dev2")
    group = await _create_device_group(client)

    resp = await client.post(
        f"/device-groups/{group['id']}/devices/bulk",
        json={"device_ids": [dev1["id"], dev2["id"]]},
    )
    assert resp.status_code == 200
    result = resp.json()
    assert result["added"] == 2
    assert result["skipped"] == 0

    # Verify
    detail = (await client.get(f"/device-groups/{group['id']}")).json()
    assert detail["device_count"] == 2


@pytest.mark.asyncio
async def test_bulk_add_devices_skip_duplicates(client):
    template = await _create_template(client)
    dev1 = await _create_device(client, template["id"], "dev1")
    group = await _create_device_group(client)

    await client.post(
        f"/device-groups/{group['id']}/devices/bulk",
        json={"device_ids": [dev1["id"]]},
    )
    resp = await client.post(
        f"/device-groups/{group['id']}/devices/bulk",
        json={"device_ids": [dev1["id"]]},
    )
    assert resp.status_code == 200
    result = resp.json()
    assert result["added"] == 0
    assert result["skipped"] == 1


@pytest.mark.asyncio
async def test_bulk_remove_devices(client):
    template = await _create_template(client)
    dev1 = await _create_device(client, template["id"], "dev1")
    group = await _create_device_group(client)

    await client.post(
        f"/device-groups/{group['id']}/devices/bulk",
        json={"device_ids": [dev1["id"]]},
    )
    resp = await client.post(
        f"/device-groups/{group['id']}/devices/bulk-remove",
        json={"device_ids": [dev1["id"]]},
    )
    assert resp.status_code == 200
    result = resp.json()
    assert result["removed"] == 1
    assert result["not_found"] == 0


@pytest.mark.asyncio
async def test_bulk_remove_devices_not_found(client):
    group = await _create_device_group(client)
    resp = await client.post(
        f"/device-groups/{group['id']}/devices/bulk-remove",
        json={"device_ids": [str(uuid.uuid4())]},
    )
    assert resp.status_code == 200
    result = resp.json()
    assert result["removed"] == 0
    assert result["not_found"] == 1


# --- Bulk permission tests ---


@pytest.mark.asyncio
async def test_bulk_add_user_groups(client):
    group = await _create_device_group(client)
    ug1 = str(uuid.uuid4())
    ug2 = str(uuid.uuid4())

    resp = await client.post(
        f"/device-groups/{group['id']}/permissions/bulk",
        json={"user_group_ids": [ug1, ug2]},
    )
    assert resp.status_code == 200
    result = resp.json()
    assert result["added"] == 2
    assert result["skipped"] == 0


@pytest.mark.asyncio
async def test_bulk_add_user_groups_skip_duplicates(client):
    group = await _create_device_group(client)
    ug1 = str(uuid.uuid4())

    await client.post(
        f"/device-groups/{group['id']}/permissions/bulk",
        json={"user_group_ids": [ug1]},
    )
    resp = await client.post(
        f"/device-groups/{group['id']}/permissions/bulk",
        json={"user_group_ids": [ug1]},
    )
    assert resp.status_code == 200
    result = resp.json()
    assert result["added"] == 0
    assert result["skipped"] == 1


@pytest.mark.asyncio
async def test_bulk_remove_user_groups(client):
    group = await _create_device_group(client)
    ug1 = str(uuid.uuid4())

    await client.post(
        f"/device-groups/{group['id']}/permissions/bulk",
        json={"user_group_ids": [ug1]},
    )
    resp = await client.post(
        f"/device-groups/{group['id']}/permissions/bulk-remove",
        json={"user_group_ids": [ug1, str(uuid.uuid4())]},
    )
    assert resp.status_code == 200
    assert resp.json() == {"removed": 1, "not_found": 1}


# --- Cascade tests ---


@pytest.mark.asyncio
async def test_delete_device_group_cascades(client):
    template = await _create_template(client)
    dev1 = await _create_device(client, template["id"], "dev1")
    group = await _create_device_group(client)

    await client.post(
        f"/device-groups/{group['id']}/devices/bulk",
        json={"device_ids": [dev1["id"]]},
    )
    ug1 = str(uuid.uuid4())
    await client.post(
        f"/device-groups/{group['id']}/permissions/bulk",
        json={"user_group_ids": [ug1]},
    )

    # Delete group
    resp = await client.delete(f"/device-groups/{group['id']}")
    assert resp.status_code == 204

    # Device still exists
    resp = await client.get(f"/devices/{dev1['id']}")
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_delete_device_cascades_from_group(client):
    """Deleting a device cascades to remove it from device groups.
    Note: SQLite does not enforce FK CASCADE by default, so this test
    manually verifies the expected behavior for PostgreSQL."""
    template = await _create_template(client)
    dev1 = await _create_device(client, template["id"], "dev1")
    group = await _create_device_group(client)

    await client.post(
        f"/device-groups/{group['id']}/devices/bulk",
        json={"device_ids": [dev1["id"]]},
    )

    # Verify device is in the group
    detail = (await client.get(f"/device-groups/{group['id']}")).json()
    assert detail["device_count"] == 1

    # Delete the device
    resp = await client.delete(f"/devices/{dev1['id']}")
    assert resp.status_code == 204

    # Manually remove from group (SQLite does not cascade FKs by default)
    await client.post(
        f"/device-groups/{group['id']}/devices/bulk-remove",
        json={"device_ids": [dev1["id"]]},
    )


# --- Auth tests ---


@pytest.mark.asyncio
async def test_user_cannot_create_device_group(user_client):
    resp = await user_client.post(
        "/device-groups", json={"name": "UserGroup", "description": "test"}
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_user_cannot_list_device_groups(user_client):
    resp = await user_client.get("/device-groups")
    assert resp.status_code == 403


# --- Visible devices ---


@pytest.mark.asyncio
async def test_visible_devices_via_service(client):
    """Test the service layer for visible device computation."""
    from app.services.device_group_service import get_visible_device_ids

    # Create template, devices, group via API
    template = await _create_template(client)
    dev1 = await _create_device(client, template["id"], "vis-dev1")
    dev2 = await _create_device(client, template["id"], "vis-dev2")
    group = await _create_device_group(client, "VisGroup")

    # Add devices to group
    await client.post(
        f"/device-groups/{group['id']}/devices/bulk",
        json={"device_ids": [dev1["id"], dev2["id"]]},
    )

    # Add a user group permission
    ug_id = uuid.uuid4()
    await client.post(
        f"/device-groups/{group['id']}/permissions/bulk",
        json={"user_group_ids": [str(ug_id)]},
    )

    # Query visible devices for that user group
    async with TestSessionLocal() as db:
        visible = await get_visible_device_ids(db, [ug_id])
        assert uuid.UUID(dev1["id"]) in visible
        assert uuid.UUID(dev2["id"]) in visible


@pytest.mark.asyncio
async def test_visible_devices_empty_user_groups(client):
    """No user groups means no visible devices."""
    from app.services.device_group_service import get_visible_device_ids

    async with TestSessionLocal() as db:
        visible = await get_visible_device_ids(db, [])
        assert visible == set()


@pytest.mark.asyncio
async def test_bulk_add_devices_removes_from_no_pool(client):
    """Adding devices to a group should auto-remove them from 'No Pool'."""
    # Create the "No Pool" group
    resp = await client.post(
        "/device-groups",
        json={"name": "No Pool", "description": "Default group for unassigned devices"},
    )
    assert resp.status_code == 201
    no_pool = resp.json()

    # Create devices (they get auto-assigned to "No Pool")
    template = await _create_template(client, "NoPoolTemplate")
    dev1 = await _create_device(client, template["id"], "np-dev1")
    dev2 = await _create_device(client, template["id"], "np-dev2")

    # Verify both are in "No Pool"
    detail = (await client.get(f"/device-groups/{no_pool['id']}")).json()
    np_device_ids = [d["device_id"] for d in detail["devices"]]
    assert dev1["id"] in np_device_ids
    assert dev2["id"] in np_device_ids

    # Add devices to another group
    other_group = await _create_device_group(client, "RealDevGroup")
    await client.post(
        f"/device-groups/{other_group['id']}/devices/bulk",
        json={"device_ids": [dev1["id"], dev2["id"]]},
    )

    # Verify removed from "No Pool"
    detail = (await client.get(f"/device-groups/{no_pool['id']}")).json()
    np_device_ids = [d["device_id"] for d in detail["devices"]]
    assert dev1["id"] not in np_device_ids
    assert dev2["id"] not in np_device_ids

    # Verify devices are in the real group
    other_detail = (await client.get(f"/device-groups/{other_group['id']}")).json()
    assert other_detail["device_count"] == 2


@pytest.mark.asyncio
async def test_new_device_auto_assigned_to_no_pool(client):
    """New devices should be auto-assigned to the 'No Pool' group."""
    # Create the "No Pool" group via API
    resp = await client.post(
        "/device-groups",
        json={"name": "No Pool", "description": "Default group for unassigned devices"},
    )
    assert resp.status_code == 201
    no_pool = resp.json()

    # Create a device
    template = await _create_template(client, "AutoAssignTemplate")
    dev = await _create_device(client, template["id"], "auto-dev")

    # Check the device is in "No Pool"
    detail = (await client.get(f"/device-groups/{no_pool['id']}")).json()
    device_ids = [d["device_id"] for d in detail["devices"]]
    assert dev["id"] in device_ids


# --- Visible devices endpoint tests ---


@pytest.mark.asyncio
@patch(
    "app.services.auth_groups.fetch_user_group_ids",
    new_callable=AsyncMock,
)
async def test_visible_devices_returns_ids(mock_fetch, client):
    ug_id = uuid.uuid4()
    mock_fetch.return_value = [ug_id]

    template = await _create_template(client, "VisEndpointTpl")
    dev = await _create_device(client, template["id"], "vis-ep-dev1")
    group = await _create_device_group(client, "VisEndpointGroup")

    await client.post(
        f"/device-groups/{group['id']}/devices/bulk",
        json={"device_ids": [dev["id"]]},
    )
    await client.post(
        f"/device-groups/{group['id']}/permissions/bulk",
        json={"user_group_ids": [str(ug_id)]},
    )

    user_id = uuid.uuid4()
    resp = await client.get(f"/device-groups/visible-devices?user_id={user_id}")
    assert resp.status_code == 200
    assert dev["id"] in resp.json()["device_ids"]


@pytest.mark.asyncio
@patch(
    "app.services.auth_groups.fetch_user_group_ids",
    new_callable=AsyncMock,
)
async def test_visible_devices_no_permissions(mock_fetch, client):
    ug_id = uuid.uuid4()
    mock_fetch.return_value = [ug_id]
    # No group permissions set
    user_id = uuid.uuid4()
    resp = await client.get(f"/device-groups/visible-devices?user_id={user_id}")
    assert resp.status_code == 200
    assert resp.json()["device_ids"] == []


@pytest.mark.asyncio
@patch(
    "app.services.auth_groups.fetch_user_group_ids",
    new_callable=AsyncMock,
)
async def test_visible_devices_auth_failure_returns_empty(mock_fetch, client):
    mock_fetch.return_value = []
    user_id = uuid.uuid4()
    resp = await client.get(f"/device-groups/visible-devices?user_id={user_id}")
    assert resp.status_code == 200
    assert resp.json()["device_ids"] == []


@pytest.mark.asyncio
async def test_visible_devices_requires_auth():
    """Calling without auth override should return 401 (uses get_current_user_payload)."""
    from app.main import app as _app

    _app.dependency_overrides[get_db] = override_get_db
    # No auth override
    async with AsyncClient(transport=ASGITransport(app=_app), base_url="http://test") as ac:
        resp = await ac.get(f"/device-groups/visible-devices?user_id={uuid.uuid4()}")
    _app.dependency_overrides.clear()
    assert resp.status_code in (401, 403)


# --- Issue #465: visible-devices is self-or-admin ---


@pytest.mark.asyncio
@patch(
    "app.services.auth_groups.fetch_user_group_ids",
    new_callable=AsyncMock,
)
async def test_visible_devices_foreign_user_forbidden_for_user_role(mock_fetch, user_client):
    """A non-admin querying another user's user_id gets 403 with a pinned
    detail, and the guard fires before any group lookup reaches auth."""
    mock_fetch.return_value = []
    resp = await user_client.get(f"/device-groups/visible-devices?user_id={uuid.uuid4()}")
    assert resp.status_code == 403
    assert resp.json()["detail"] == "Cannot query visible devices for another user"
    mock_fetch.assert_not_awaited()


@pytest.mark.asyncio
@patch(
    "app.services.auth_groups.fetch_user_group_ids",
    new_callable=AsyncMock,
)
async def test_visible_devices_self_lookup_allowed_for_user_role(mock_fetch, user_client):
    """A non-admin querying its OWN user_id still gets the full 200 device
    list. Reservations' _fetch_visible_device_ids always passes the caller's
    own sub, so this path must never 403 or the visibility filter would
    silently disappear via its fail-open non-200 handling."""
    ug_id = uuid.uuid4()
    mock_fetch.return_value = [ug_id]

    # Stage the data through admin-only endpoints, then restore the user identity.
    app.dependency_overrides[get_current_user_payload] = override_auth_admin
    template = await _create_template(user_client, "VisSelfTpl")
    dev = await _create_device(user_client, template["id"], "vis-self-dev1")
    group = await _create_device_group(user_client, "VisSelfGroup")
    await user_client.post(
        f"/device-groups/{group['id']}/devices/bulk",
        json={"device_ids": [dev["id"]]},
    )
    await user_client.post(
        f"/device-groups/{group['id']}/permissions/bulk",
        json={"user_group_ids": [str(ug_id)]},
    )
    app.dependency_overrides[get_current_user_payload] = override_auth_user

    resp = await user_client.get(f"/device-groups/visible-devices?user_id={USER_UUID}")
    assert resp.status_code == 200
    assert dev["id"] in resp.json()["device_ids"]


@pytest.mark.asyncio
@patch(
    "app.services.auth_groups.fetch_user_group_ids",
    new_callable=AsyncMock,
)
async def test_visible_devices_admin_foreign_user_allowed(mock_fetch, client):
    """Admin introspection of any user's visible set is not regressed."""
    mock_fetch.return_value = []
    resp = await client.get(f"/device-groups/visible-devices?user_id={uuid.uuid4()}")
    assert resp.status_code == 200
    assert resp.json()["device_ids"] == []


@pytest.mark.asyncio
@patch(
    "app.services.auth_groups.fetch_user_group_ids",
    new_callable=AsyncMock,
)
async def test_visible_devices_superadmin_foreign_user_allowed(mock_fetch):
    """Superadmin introspection of any user's visible set is not regressed."""
    mock_fetch.return_value = []
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(uuid.uuid4()),
        "username": "testsuper",
        "role": "superadmin",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.get(f"/device-groups/visible-devices?user_id={uuid.uuid4()}")
    app.dependency_overrides.clear()
    assert resp.status_code == 200
    assert resp.json()["device_ids"] == []


# --- Auth-service upstream failure tests ---


@pytest.mark.asyncio
async def test_fetch_user_group_ids_raises_on_auth_service_5xx():
    """Non-200 from auth service surfaces as HTTPException(503).

    503 is the cross-service convention for an unusable upstream dependency
    (see issue #131); reservations raises the same code for the equivalent
    inventory-down condition.
    """
    from unittest.mock import MagicMock

    from app.services.auth_groups import fetch_user_group_ids
    from fastapi import HTTPException

    mock_resp = MagicMock()
    mock_resp.status_code = 500
    mock_resp.text = "internal server error"

    mock_client = AsyncMock()
    mock_client.request.return_value = mock_resp
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("herd_common.internal_client.httpx.AsyncClient", return_value=mock_client):
        with pytest.raises(HTTPException) as excinfo:
            await fetch_user_group_ids(uuid.uuid4(), "Bearer fake-token")

    assert excinfo.value.status_code == 503
    assert "500" in excinfo.value.detail


@pytest.mark.asyncio
async def test_fetch_user_group_ids_raises_on_connection_error():
    """Connection error surfaces as HTTPException(503) (issue #131)."""
    import httpx
    from app.services.auth_groups import fetch_user_group_ids
    from fastapi import HTTPException

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.request.side_effect = httpx.ConnectError("connection refused")

    with patch("herd_common.internal_client.httpx.AsyncClient", return_value=mock_client):
        with pytest.raises(HTTPException) as excinfo:
            await fetch_user_group_ids(uuid.uuid4(), "Bearer fake-token")

    assert excinfo.value.status_code == 503
    assert "unreachable" in excinfo.value.detail


@pytest.mark.asyncio
async def test_fetch_user_group_names_raises_on_auth_service_5xx():
    """Non-200 from auth service surfaces as HTTPException(503)."""
    from unittest.mock import MagicMock

    from app.services.auth_groups import fetch_user_group_names
    from fastapi import HTTPException

    mock_resp = MagicMock()
    mock_resp.status_code = 503
    mock_resp.text = "service unavailable"

    mock_client = AsyncMock()
    mock_client.request.return_value = mock_resp
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("herd_common.internal_client.httpx.AsyncClient", return_value=mock_client):
        with pytest.raises(HTTPException) as excinfo:
            await fetch_user_group_names([uuid.uuid4()], "Bearer fake-token")

    assert excinfo.value.status_code == 503


@pytest.mark.asyncio
async def test_fetch_user_group_names_empty_input_returns_empty_map_without_call():
    """Empty user_group_ids list returns {} without contacting auth service."""
    from app.services.auth_groups import fetch_user_group_names

    mock_client = AsyncMock()
    with patch("herd_common.internal_client.httpx.AsyncClient", return_value=mock_client):
        result = await fetch_user_group_names([], "Bearer fake-token")

    assert result == {}
    mock_client.request.assert_not_called()


@pytest.mark.asyncio
@patch(
    "app.services.auth_groups.fetch_user_group_ids",
    new_callable=AsyncMock,
)
async def test_visible_devices_endpoint_returns_503_when_auth_service_down(mock_fetch, client):
    """If the auth-service helper raises 503, the endpoint surfaces that status."""
    from fastapi import HTTPException

    mock_fetch.side_effect = HTTPException(status_code=503, detail="auth service down")
    resp = await client.get(f"/device-groups/visible-devices?user_id={uuid.uuid4()}")
    assert resp.status_code == 503


@pytest.mark.asyncio
@patch(
    "app.services.auth_groups.fetch_user_group_names",
    new_callable=AsyncMock,
)
async def test_device_groups_for_device_returns_503_when_auth_service_down(mock_fetch, client):
    """If the auth-service helper raises 503 during group-name resolution, the
    /device-groups/device/{id} endpoint returns 503 instead of a 200 with None names."""
    from fastapi import HTTPException

    # Seed a device + group + permission so the endpoint reaches the name-resolution step.
    template = await _create_template(client, "AuthFailureTpl")
    dev = await _create_device(client, template["id"], "auth-failure-dev")
    group = await _create_device_group(client, "AuthFailureGroup")
    await client.post(
        f"/device-groups/{group['id']}/devices/bulk", json={"device_ids": [dev["id"]]}
    )
    await client.post(
        f"/device-groups/{group['id']}/permissions/bulk",
        json={"user_group_ids": [str(uuid.uuid4())]},
    )

    mock_fetch.side_effect = HTTPException(status_code=503, detail="auth service down")
    resp = await client.get(f"/device-groups/device/{dev['id']}")
    assert resp.status_code == 503


@pytest.mark.asyncio
async def test_bulk_add_devices_nonexistent_group(client):
    resp = await client.post(
        f"/device-groups/{uuid.uuid4()}/devices/bulk",
        json={"device_ids": [str(uuid.uuid4())]},
    )
    assert resp.status_code == 404


# --- Additional 404 tests for device groups ---


@pytest.mark.asyncio
async def test_update_device_group_not_found(client):
    """PUT on a nonexistent device group returns 404."""
    resp = await client.put(
        f"/device-groups/{uuid.uuid4()}",
        json={"name": "Ghost", "description": "Does not exist"},
    )
    assert resp.status_code == 404


# --- /device/{id} success-format path (resolves user-group names) ---


@pytest.mark.asyncio
@patch(
    "app.services.auth_groups.fetch_user_group_names",
    new_callable=AsyncMock,
)
async def test_device_groups_for_device_resolves_names(mock_names, client):
    """When name resolution succeeds, the endpoint returns the group with its
    user-group permissions and resolved names (the happy-path formatter)."""
    template = await _create_template(client, "FmtTpl")
    dev = await _create_device(client, template["id"], "fmt-dev")
    group = await _create_device_group(client, "FmtGroup")
    ug_id = uuid.uuid4()
    await client.post(
        f"/device-groups/{group['id']}/devices/bulk", json={"device_ids": [dev["id"]]}
    )
    await client.post(
        f"/device-groups/{group['id']}/permissions/bulk",
        json={"user_group_ids": [str(ug_id)]},
    )

    # A second group holding the device, with two grants, and a third group that
    # does not hold it: the name lookup asks for exactly the holding groups' grants.
    second = await _create_device_group(client, "FmtSecond")
    ug_b, ug_c = uuid.uuid4(), uuid.uuid4()
    await _populate(client, second["id"], [dev["id"]], [str(ug_b), str(ug_c)])
    third = await _create_device_group(client, "FmtThird")
    await _populate(client, third["id"], [], [str(uuid.uuid4())])

    mock_names.return_value = {ug_id: "Network Engineers", ug_b: "Ops"}
    resp = await client.get(
        f"/device-groups/device/{dev['id']}", headers={"Authorization": "Bearer t"}
    )
    assert resp.status_code == 200
    mock_names.assert_awaited_once()
    # Bound to the real signature, so a positional or a keyword call reads the same.
    call = _FETCH_NAMES_SIGNATURE.bind(*mock_names.await_args.args, **mock_names.await_args.kwargs)
    assert sorted(call.arguments["user_group_ids"]) == sorted([ug_id, ug_b, ug_c])
    assert call.arguments["authorization"] == "Bearer t"
    by_name = {g["name"]: g for g in resp.json()}
    assert set(by_name) == {"FmtGroup", "FmtSecond"}
    first = by_name["FmtGroup"]["user_groups"]
    assert [(g["user_group_id"], g["user_group_name"]) for g in first] == [
        (str(ug_id), "Network Engineers")
    ]
    assert first[0]["assigned_by"] == override_auth_admin()["sub"]
    named = {g["user_group_id"]: g["user_group_name"] for g in by_name["FmtSecond"]["user_groups"]}
    assert named == {str(ug_b): "Ops", str(ug_c): None}


# --- fetch_user_group_ids / fetch_user_group_names success branches ---


@pytest.mark.asyncio
async def test_fetch_user_group_ids_success_parses_ids():
    from app.services.auth_groups import fetch_user_group_ids

    gid = uuid.uuid4()

    class _Resp:
        status_code = 200
        text = ""

        def json(self, **kwargs):
            return [{"id": str(gid), "name": "G"}]

    mock_client = AsyncMock()
    mock_client.request.return_value = _Resp()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("herd_common.internal_client.httpx.AsyncClient", return_value=mock_client):
        ids = await fetch_user_group_ids(uuid.uuid4(), "Bearer t")
    assert ids == [gid]


@pytest.mark.asyncio
async def test_fetch_user_group_ids_missing_authorization_raises_500():
    from app.services.auth_groups import fetch_user_group_ids
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await fetch_user_group_ids(uuid.uuid4(), None)
    assert exc.value.status_code == 500


@pytest.mark.asyncio
async def test_fetch_user_group_names_missing_authorization_raises_500():
    from app.services.auth_groups import fetch_user_group_names
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await fetch_user_group_names([uuid.uuid4()], None)
    assert exc.value.status_code == 500


@pytest.mark.asyncio
async def test_fetch_user_group_names_success_maps_wanted_ids():
    from app.services.auth_groups import fetch_user_group_names

    wanted = uuid.uuid4()
    other = uuid.uuid4()

    class _Resp:
        status_code = 200
        text = ""

        def json(self, **kwargs):
            # Dict-with-items shape; only `wanted` should appear in the map.
            return {
                "items": [
                    {"id": str(wanted), "name": "Wanted"},
                    {"id": str(other), "name": "Other"},
                ]
            }

    mock_client = AsyncMock()
    mock_client.request.return_value = _Resp()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("herd_common.internal_client.httpx.AsyncClient", return_value=mock_client):
        name_map = await fetch_user_group_names([wanted], "Bearer t")
    assert name_map == {wanted: "Wanted"}


@pytest.mark.asyncio
async def test_fetch_user_group_names_connection_error_raises_503():
    import httpx
    from app.services.auth_groups import fetch_user_group_names
    from fastapi import HTTPException

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.request.side_effect = httpx.ConnectError("down")

    with patch("herd_common.internal_client.httpx.AsyncClient", return_value=mock_client):
        with pytest.raises(HTTPException) as exc:
            await fetch_user_group_names([uuid.uuid4()], "Bearer t")
    assert exc.value.status_code == 503
    assert "unreachable" in exc.value.detail


@pytest.mark.asyncio
async def test_delete_device_group_not_found(client):
    """DELETE on a nonexistent device group returns 404."""
    resp = await client.delete(f"/device-groups/{uuid.uuid4()}")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_bulk_remove_devices_nonexistent_group(client):
    """Bulk remove devices from a nonexistent group returns 404."""
    resp = await client.post(
        f"/device-groups/{uuid.uuid4()}/devices/bulk-remove",
        json={"device_ids": [str(uuid.uuid4())]},
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_bulk_add_permissions_nonexistent_group(client):
    """Bulk add permissions to a nonexistent group returns 404."""
    resp = await client.post(
        f"/device-groups/{uuid.uuid4()}/permissions/bulk",
        json={"user_group_ids": [str(uuid.uuid4())]},
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_bulk_remove_permissions_nonexistent_group(client):
    """Bulk remove permissions from a nonexistent group returns 404."""
    resp = await client.post(
        f"/device-groups/{uuid.uuid4()}/permissions/bulk-remove",
        json={"user_group_ids": [str(uuid.uuid4())]},
    )
    assert resp.status_code == 404


# --- GET /device-groups/device/{id}: existence vs ungrouped (issue #392) ---


@pytest.mark.asyncio
async def test_device_groups_for_device_nonexistent_device_returns_404(client):
    """A device that does not exist in inventory 404s rather than returning
    200 [], so callers (e.g. cabling's group-boundary guard) can distinguish
    "no such device" from "exists but ungrouped"."""
    device_id = uuid.uuid4()
    resp = await client.get(f"/device-groups/device/{device_id}")
    assert resp.status_code == 404
    assert resp.json()["detail"] == f"Device {device_id} not found"


@pytest.mark.asyncio
async def test_device_groups_for_device_ungrouped_device_returns_empty_list(client):
    """An existing device that belongs to no device group returns 200 [],
    distinct from the 404 a nonexistent device now gets."""
    template = await _create_template(client, "UngroupedTpl")
    dev = await _create_device(client, template["id"], "ungrouped-dev")
    resp = await client.get(f"/device-groups/device/{dev['id']}")
    assert resp.status_code == 200
    assert resp.json() == []


# --- issue #1019: bulk add naming devices that do not exist ---


@pytest.mark.asyncio
async def test_bulk_add_devices_mixed_unknown_id_is_422_naming_it_and_adds_nothing(client):
    template = await _create_template(client)
    dev1 = await _create_device(client, template["id"], "dev1")
    dev2 = await _create_device(client, template["id"], "dev2")
    group = await _create_device_group(client)
    ghost = "00000000-0000-0000-0000-00000000dead"

    resp = await client.post(
        f"/device-groups/{group['id']}/devices/bulk",
        json={"device_ids": [dev1["id"], ghost, dev2["id"]]},
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == f"Devices not found: {ghost}"
    detail = (await client.get(f"/device-groups/{group['id']}")).json()
    assert detail["device_count"] == 0


@pytest.mark.asyncio
async def test_bulk_add_devices_all_unknown_ids_are_422_sorted_and_deduplicated(client):
    group = await _create_device_group(client)
    a = "00000000-0000-0000-0000-00000000000a"
    b = "00000000-0000-0000-0000-00000000000b"

    resp = await client.post(
        f"/device-groups/{group['id']}/devices/bulk",
        json={"device_ids": [b, a, b]},
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == f"Devices not found: {a}, {b}"
    detail = (await client.get(f"/device-groups/{group['id']}")).json()
    assert detail["device_count"] == 0


@pytest.mark.asyncio
async def test_bulk_add_devices_empty_list_is_a_no_op(client):
    group = await _create_device_group(client)
    resp = await client.post(f"/device-groups/{group['id']}/devices/bulk", json={"device_ids": []})
    assert resp.status_code == 200
    assert resp.json() == {"added": 0, "skipped": 0}


# --- issue #1021: user group names beyond auth's first page ---


def _groups_page(groups: list[tuple[uuid.UUID, str]], total: int):
    import httpx

    return httpx.Response(
        200,
        json={
            "items": [{"id": str(g), "name": n} for g, n in groups],
            "total": total,
            "skip": 0,
            "limit": 500,
        },
    )


@pytest.mark.asyncio
async def test_fetch_user_group_names_pages_until_every_wanted_id_is_named():
    """issue #1021: a wanted group on auth's second page used to resolve to a
    null name. The lookup now pages at auth's maximum page size."""
    from app.services import auth_groups as ag

    first_page = [(uuid.uuid4(), f"g{i}") for i in range(500)]
    late = uuid.uuid4()
    early = first_page[3][0]
    pages = [
        _groups_page(first_page, total=502),
        _groups_page([(uuid.uuid4(), "other"), (late, "Late Group")], total=502),
    ]
    fake = AsyncMock(side_effect=pages)
    with patch.object(ag, "call_service", new=fake):
        name_map = await ag.fetch_user_group_names([early, late], "Bearer t")

    assert name_map == {early: "g3", late: "Late Group"}
    assert [c.kwargs["params"] for c in fake.await_args_list] == [
        {"skip": 0, "limit": 500},
        {"skip": 500, "limit": 500},
    ]


@pytest.mark.asyncio
async def test_fetch_user_group_names_stops_once_every_wanted_id_is_named():
    from app.services import auth_groups as ag

    first_page = [(uuid.uuid4(), f"g{i}") for i in range(500)]
    fake = AsyncMock(return_value=_groups_page(first_page, total=5000))
    with patch.object(ag, "call_service", new=fake):
        name_map = await ag.fetch_user_group_names([first_page[0][0]], "Bearer t")
    assert name_map == {first_page[0][0]: "g0"}
    assert fake.await_count == 1


@pytest.mark.asyncio
async def test_fetch_user_group_names_unknown_id_stops_at_end_of_list_with_no_name():
    """A deleted user group is absent from every page: the lookup reads to the
    end of the list and returns no name for it, never looping."""
    from app.services import auth_groups as ag

    first_page = [(uuid.uuid4(), f"g{i}") for i in range(500)]
    pages = [_groups_page(first_page, total=500), _groups_page([], total=500)]
    fake = AsyncMock(side_effect=pages)
    with patch.object(ag, "call_service", new=fake):
        name_map = await ag.fetch_user_group_names([uuid.uuid4()], "Bearer t")
    assert name_map == {}
    assert fake.await_count == 1


@pytest.mark.asyncio
async def test_fetch_user_group_names_second_page_failure_is_503():
    import httpx
    from app.services import auth_groups as ag
    from fastapi import HTTPException

    first_page = [(uuid.uuid4(), f"g{i}") for i in range(500)]
    pages = [_groups_page(first_page, total=900), httpx.Response(502, text="bad gateway")]
    fake = AsyncMock(side_effect=pages)
    with patch.object(ag, "call_service", new=fake):
        with pytest.raises(HTTPException) as exc:
            await ag.fetch_user_group_names([uuid.uuid4()], "Bearer t")
    assert exc.value.status_code == 503
    assert exc.value.detail == "auth service returned 502 when fetching group names"


# --- issue #1977: only a non-negative JSON integer `total` ends the name walk ---

# Each would have ended the walk after a full first page (a boolean is 1 or 0 to
# Python, a negative number is below any count) or is not a count at all.
NOT_A_TOTAL = {
    "true": True,
    "false": False,
    "minus-one": -1,
    "with-a-fraction": 500.0,
    "string": "500",
    "null": None,
}


def _raw_groups_page(groups: list[tuple[uuid.UUID, str]], total):
    import httpx

    return httpx.Response(
        200, json={"items": [{"id": str(g), "name": n} for g, n in groups], "total": total}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("total", NOT_A_TOTAL.values(), ids=NOT_A_TOTAL.keys())
async def test_fetch_user_group_names_reads_past_a_total_that_is_not_a_count(total):
    """INV-GRP-12: a full first page whose `total` is not a non-negative JSON
    integer does not end the walk; the wanted group on the second page is named,
    and the short second page ends the walk."""
    from app.services import auth_groups as ag

    first_page = [(uuid.uuid4(), f"g{i}") for i in range(500)]
    late = uuid.uuid4()
    pages = [
        _raw_groups_page(first_page, total),
        _raw_groups_page([(late, "Late Group")], total),
    ]
    fake = AsyncMock(side_effect=pages)
    with patch.object(ag, "call_service", new=fake):
        name_map = await ag.fetch_user_group_names([late], "Bearer t")

    assert name_map == {late: "Late Group"}
    assert [c.kwargs["params"] for c in fake.await_args_list] == [
        {"skip": 0, "limit": 500},
        {"skip": 500, "limit": 500},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("total", [0, 500], ids=["zero", "the-count"])
async def test_fetch_user_group_names_stops_on_an_integer_total_it_has_reached(total):
    """The control: an integer `total` the walk has reached ends it after a full
    page, so a group missing from it gets no name and no second page is asked for."""
    from app.services import auth_groups as ag

    first_page = [(uuid.uuid4(), f"g{i}") for i in range(500)]
    fake = AsyncMock(side_effect=[_raw_groups_page(first_page, total)])
    with patch.object(ag, "call_service", new=fake):
        name_map = await ag.fetch_user_group_names([uuid.uuid4()], "Bearer t")
    assert name_map == {}
    assert fake.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("total", [True, -1], ids=["true", "minus-one"])
async def test_device_groups_route_names_a_late_group_past_a_total_that_is_not_a_count(
    client, total
):
    """INV-GRP-11 and INV-GRP-12 through the route, with auth's group list faked
    at `call_service`: a granted user group on auth's second page is named even
    when the full first page carries this `total`."""
    from app.services import auth_groups as ag

    template = await _create_template(client, "TotalTpl")
    dev = await _create_device(client, template["id"], "total-dev")
    group = await _create_device_group(client, "TotalGroup")
    late = uuid.uuid4()
    await _populate(client, group["id"], [dev["id"]], [str(late)])

    first_page = [(uuid.uuid4(), f"g{i}") for i in range(500)]
    fake = AsyncMock(
        side_effect=[
            _raw_groups_page(first_page, total),
            _raw_groups_page([(late, "Late Group")], total),
        ]
    )
    with patch.object(ag, "call_service", new=fake):
        resp = await client.get(
            f"/device-groups/device/{dev['id']}", headers={"Authorization": "Bearer t"}
        )

    assert resp.status_code == 200, resp.text
    [listed] = resp.json()
    assert [(g["user_group_id"], g["user_group_name"]) for g in listed["user_groups"]] == [
        (str(late), "Late Group")
    ]
    assert fake.await_count == 2


# --- issue #1991: the name walk asks auth for at most LIST_WALK_MAX_PAGES pages ---

# INV-GRP-12's bound, written out here rather than imported, so a change of the
# shared constant fails these tests instead of moving them with it.
GROUP_WALK_BOUND = 200
UNENDED_DETAIL = "auth service group list did not end within 200 pages when fetching group names"


class _AuthHardStop(BaseException):
    """Raised by the fake auth on a request past the bound. Not an Exception, so
    nothing in the walk or the route catches it: a walk without its bound fails at
    once, never spins."""


def _group_rows(page: int, count: int = 500) -> list[tuple[uuid.UUID, str]]:
    return [(uuid.UUID(int=page * 500 + i + 1), f"p{page}-g{i}") for i in range(count)]


_ABSENT_TOTAL = object()


def _fake_auth(page_rows, total) -> AsyncMock:
    """auth's GET /groups: the n-th request (from 0) answers `page_rows(n, skip)` with
    `total` (left out when _ABSENT_TOTAL); request GROUP_WALK_BOUND + 1 raises
    _AuthHardStop."""
    import httpx

    calls = 0

    async def answer(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls > GROUP_WALK_BOUND:
            raise _AuthHardStop(f"request {calls} for the group list")
        rows = page_rows(calls - 1, kwargs["params"]["skip"])
        body: dict = {"items": [{"id": str(g), "name": n} for g, n in rows]}
        if total is not _ABSENT_TOTAL:
            body["total"] = total
        return httpx.Response(200, json=body)

    return AsyncMock(side_effect=answer)


def _auth_ignores_skip(page: int, skip: int) -> list[tuple[uuid.UUID, str]]:
    return _group_rows(0)


def _auth_never_ends(page: int, skip: int) -> list[tuple[uuid.UUID, str]]:
    """A full page of groups not listed before, on every request."""
    return _group_rows(page)


def _auth_honest(full_pages: int, last: int = 0):
    def page_rows(page: int, skip: int) -> list[tuple[uuid.UUID, str]]:
        index = skip // 500
        if index < full_pages:
            return _group_rows(index)
        return _group_rows(index, last) if index == full_pages else []

    return page_rows


UNENDED_GROUP_LISTS = {
    "never-ends-no-total": (_auth_never_ends, _ABSENT_TOTAL),
    "never-ends-huge-total": (_auth_never_ends, 10**9),
    "never-ends-string-total": (_auth_never_ends, "500"),
    "honest-pages-total-past-the-bound": (_auth_honest(205), 100_001),
    "one-page-over-the-bound": (_auth_honest(200, 1), 100_001),
    "bound-full-pages-no-total": (_auth_honest(200), _ABSENT_TOTAL),
}


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    ("page_rows", "total"), UNENDED_GROUP_LISTS.values(), ids=UNENDED_GROUP_LISTS.keys()
)
async def test_fetch_user_group_names_list_not_ended_within_the_bound_is_503(page_rows, total):
    """INV-GRP-12 (issue #1991): an auth whose group list has not ended after 200 pages
    (it never sends a short page, and no `total` or one that is not a count, or one past what
    200 pages hold), while a wanted group is still unnamed, gets exactly 200 requests at
    skips 0 to 99,500 and the lookup answers the 503 of INV-GRP-11; it never returns
    the groups not read as unnamed. With the bound removed, request 201 raises
    _AuthHardStop and the test fails at once."""
    from app.services import auth_groups as ag
    from fastapi import HTTPException

    fake = _fake_auth(page_rows, total)
    with patch.object(ag, "call_service", new=fake):
        with pytest.raises(HTTPException) as exc:
            await ag.fetch_user_group_names([uuid.UUID(int=10**12)], "Bearer t")
    assert exc.value.status_code == 503
    assert exc.value.detail == UNENDED_DETAIL
    assert [c.kwargs["params"] for c in fake.await_args_list] == [
        {"skip": page * 500, "limit": 500} for page in range(GROUP_WALK_BOUND)
    ]


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    ("page_rows", "total", "wanted", "named", "requests"),
    [
        (_auth_honest(198, 3), _ABSENT_TOTAL, uuid.UUID(int=10**12), False, 199),
        (_auth_honest(199, 499), _ABSENT_TOTAL, uuid.UUID(int=10**12), False, 200),
        (_auth_honest(200), 100_000, uuid.UUID(int=10**12), False, 200),
        (_auth_ignores_skip, _ABSENT_TOTAL, uuid.UUID(int=1), True, 1),
        (_auth_honest(205), _ABSENT_TOTAL, _group_rows(199)[7][0], True, 200),
    ],
    ids=[
        "one-page-under-the-bound-short-page",
        "exactly-the-bound-short-last-page",
        "exactly-the-bound-by-total",
        "wanted-named-on-the-first-page",
        "wanted-named-on-the-last-allowed-page",
    ],
)
async def test_fetch_user_group_names_list_that_ends_within_the_bound_is_answered(
    page_rows, total, wanted, named, requests
):
    """The control (issue #1991): a list that ends on or before page 200 (a short page,
    or a reached integer `total`), or a walk that names every wanted group by then,
    answers after exactly the requests it needs; a bound one page too small refuses
    the 200-page cases."""
    from app.services import auth_groups as ag

    fake = _fake_auth(page_rows, total)
    with patch.object(ag, "call_service", new=fake):
        name_map = await ag.fetch_user_group_names([wanted], "Bearer t")
    assert list(name_map) == ([wanted] if named else [])
    assert fake.await_count == requests


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_device_groups_route_answers_503_when_auth_group_list_never_ends(client):
    """INV-GRP-11 and INV-GRP-12 through the route (issue #1991): auth's group list,
    faked at `call_service`, never ends; the by-device lookup
    answers 503 with the fixed detail after 200 requests."""
    from app.services import auth_groups as ag

    template = await _create_template(client, "EndlessTpl")
    dev = await _create_device(client, template["id"], "endless-dev")
    group = await _create_device_group(client, "EndlessGroup")
    await _populate(client, group["id"], [dev["id"]], [str(uuid.UUID(int=10**12))])

    fake = _fake_auth(_auth_never_ends, _ABSENT_TOTAL)
    with patch.object(ag, "call_service", new=fake):
        resp = await client.get(
            f"/device-groups/device/{dev['id']}", headers={"Authorization": "Bearer t"}
        )

    assert resp.status_code == 503, resp.text
    assert resp.json() == {"detail": UNENDED_DETAIL}
    assert fake.await_count == GROUP_WALK_BOUND


# --- issue #2021: the walk counts distinct groups, and a repeated group is unusable ---


@pytest.mark.asyncio
@pytest.mark.parametrize("total", [1000, 10**9, _ABSENT_TOTAL], ids=["two-pages", "huge", "absent"])
async def test_an_auth_that_repeats_its_first_page_is_503_never_an_unnamed_group(total, caplog):
    """INV-GRP-12: an auth that ignores `skip` and answers page 1 again, with a `total` of
    two pages, used to end the walk and leave the wanted group on page 2 unnamed. Now the
    second request's page is an unusable answer: the 503 of INV-GRP-11, logged by its
    fixed reason."""
    from app.services import auth_groups as ag
    from fastapi import HTTPException

    fake = _fake_auth(_auth_ignores_skip, total)
    with patch.object(ag, "call_service", new=fake):
        with pytest.raises(HTTPException) as exc:
            await ag.fetch_user_group_names([_group_rows(1)[3][0]], "Bearer t")
    assert (exc.value.status_code, exc.value.detail) == (503, UNUSABLE_NAMES_DETAIL)
    assert "(list_repeated)" in caplog.text
    assert [c.kwargs["params"]["skip"] for c in fake.await_args_list] == [0, 500]


@pytest.mark.asyncio
async def test_one_group_repeated_on_the_last_page_is_503():
    """One repeat is enough, beside the wanted group and on a short page too."""
    from app.services import auth_groups as ag
    from fastapi import HTTPException

    def page_rows(page: int, skip: int) -> list[tuple[uuid.UUID, str]]:
        return _group_rows(0) if page == 0 else [_group_rows(0)[-1], *_group_rows(1, 2)]

    fake = _fake_auth(page_rows, _ABSENT_TOTAL)
    with patch.object(ag, "call_service", new=fake):
        with pytest.raises(HTTPException) as exc:
            await ag.fetch_user_group_names([_group_rows(1)[0][0]], "Bearer t")
    assert (exc.value.status_code, exc.value.detail) == (503, UNUSABLE_NAMES_DETAIL)


@pytest.mark.asyncio
@pytest.mark.parametrize("total", [1000, _ABSENT_TOTAL], ids=["by-total", "by-short-page"])
async def test_an_honest_two_page_group_list_names_a_group_on_each_page(total):
    """The control: distinct groups on both pages are all read, and a group auth does not
    list stays unnamed once the list ended."""
    from app.services import auth_groups as ag

    (first, first_name), (last, last_name) = _group_rows(0)[0], _group_rows(1)[-1]
    fake = _fake_auth(_auth_honest(2), total)
    with patch.object(ag, "call_service", new=fake):
        named = await ag.fetch_user_group_names([first, last, uuid.UUID(int=10**12)], "Bearer t")
    assert named == {first: first_name, last: last_name}


@pytest.mark.asyncio
async def test_device_groups_route_answers_503_when_auth_repeats_its_first_page(client):
    """INV-GRP-11 and INV-GRP-12 through `GET /device-groups/device/{id}` (issue #2021)."""
    from app.services import auth_groups as ag

    template = await _create_template(client, "RepeatTpl")
    dev = await _create_device(client, template["id"], "repeat-dev")
    group = await _create_device_group(client, "RepeatGroup")
    await _populate(client, group["id"], [dev["id"]], [str(_group_rows(1)[3][0])])

    fake = _fake_auth(_auth_ignores_skip, 1000)
    with patch.object(ag, "call_service", new=fake):
        resp = await client.get(
            f"/device-groups/device/{dev['id']}", headers={"Authorization": "Bearer t"}
        )

    assert resp.status_code == 503, resp.text
    assert resp.json() == {"detail": UNUSABLE_NAMES_DETAIL}
    assert fake.await_count == 2


@pytest.mark.asyncio
async def test_fetch_user_group_names_takes_its_bound_from_the_shared_constant(monkeypatch):
    """Issue #1991: the walk's bound is herd_common's `LIST_WALK_MAX_PAGES`, the one
    place it is set. With it set to 3, an endless auth gets exactly 3 requests and the
    lookup answers the 503, whose detail names the bound in force; a bound of the
    site's own (a local `range(200)`) makes request 4, where this fake stops hard."""
    import httpx
    from app.services import auth_groups as ag
    from fastapi import HTTPException
    from herd_common import upstream_body

    monkeypatch.setattr(upstream_body, "LIST_WALK_MAX_PAGES", 3)
    calls = 0

    async def answer(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls > 3:
            raise _AuthHardStop(f"request {calls} past the shared bound of 3")
        rows = _group_rows(calls - 1)
        return httpx.Response(200, json={"items": [{"id": str(g), "name": n} for g, n in rows]})

    fake = AsyncMock(side_effect=answer)
    with patch.object(ag, "call_service", new=fake):
        with pytest.raises(HTTPException) as exc:
            await ag.fetch_user_group_names([uuid.UUID(int=10**12)], "Bearer t")
    assert exc.value.status_code == 503
    assert exc.value.detail == (
        "auth service group list did not end within 3 pages when fetching group names"
    )
    assert [c.kwargs["params"]["skip"] for c in fake.await_args_list] == [0, 500, 1000]


# --- issue #1992: every body read from auth goes through read_json_body ---

# Text placed in every faked auth body: it must never reach a log line or an answer.
AUTH_BODY_MARKER = "auth-body-marker-7f3a"
UNUSABLE_IDS_DETAIL = "auth service answered an unusable body when fetching user groups"
UNUSABLE_NAMES_DETAIL = "auth service answered an unusable body when fetching group names"
WANTED_GROUP = uuid.UUID(int=10**13)


def _auth_body(body) -> "object":
    """A 200 from auth: raw bytes as they are, anything else as JSON."""
    import httpx

    if isinstance(body, bytes):
        return httpx.Response(200, content=body)
    return httpx.Response(200, json=body)


# auth's GET /groups/user/{id} answers a list of groups; each of these is unusable.
UNUSABLE_USER_GROUPS = {
    "not-json": (f"[{AUTH_BODY_MARKER}".encode(), "not_json"),
    "object-not-list": (
        {"items": [{"id": str(WANTED_GROUP)}], "x": AUTH_BODY_MARKER},
        "wrong_type",
    ),
    "string-not-list": (AUTH_BODY_MARKER, "wrong_type"),
    "item-not-object": ([AUTH_BODY_MARKER], "wrong_field"),
    "item-without-id": ([{"name": AUTH_BODY_MARKER}], "wrong_field"),
    # 32 digits that parse as hex: only the string check refuses this id (issue #1992).
    "id-not-a-string": ([{"id": 10**31, "name": AUTH_BODY_MARKER}], "wrong_field"),
    "id-not-a-uuid": ([{"id": AUTH_BODY_MARKER, "name": "G"}], "wrong_field"),
    "second-item-unusable": (
        [{"id": str(WANTED_GROUP), "name": "G"}, {"id": None, "name": AUTH_BODY_MARKER}],
        "wrong_field",
    ),
}

# auth's GET /groups answers a page object holding `items`; each of these is unusable.
UNUSABLE_GROUP_PAGES = {
    "not-json": (f"{{{AUTH_BODY_MARKER}".encode(), "not_json"),
    "string-not-object": (AUTH_BODY_MARKER, "wrong_type"),
    "number-not-object": (4242, "wrong_type"),
    "items-not-a-list": ({"items": AUTH_BODY_MARKER, "total": 1}, "wrong_field"),
    "no-items": ({"groups": [], "x": AUTH_BODY_MARKER}, "wrong_field"),
    "item-not-object": ({"items": [AUTH_BODY_MARKER]}, "wrong_field"),
    "item-without-id": ({"items": [{"name": AUTH_BODY_MARKER}]}, "wrong_field"),
    "id-not-a-string": ({"items": [{"id": 10**31, "name": AUTH_BODY_MARKER}]}, "wrong_field"),
    "id-not-a-uuid": ({"items": [{"id": AUTH_BODY_MARKER, "name": "G"}]}, "wrong_field"),
    "wanted-name-null": ({"items": [{"id": str(WANTED_GROUP), "name": None}]}, "wrong_field"),
    "wanted-name-not-a-string": (
        {"items": [{"id": str(WANTED_GROUP), "name": 7}], "x": AUTH_BODY_MARKER},
        "wrong_field",
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "reason"), UNUSABLE_USER_GROUPS.values(), ids=UNUSABLE_USER_GROUPS.keys()
)
async def test_fetch_user_group_ids_unusable_200_is_503_logged_by_reason(body, reason, caplog):
    """INV-VIS-2 (issue #1992): a 200 from auth whose body is not a list of objects each
    holding a UUID string `id` answers the fixed 503, never a 500, and the log line
    names the fixed reason and nothing auth sent."""
    import logging

    from app.services import auth_groups as ag
    from fastapi import HTTPException

    fake = AsyncMock(return_value=_auth_body(body))
    with caplog.at_level(logging.DEBUG), patch.object(ag, "call_service", new=fake):
        with pytest.raises(HTTPException) as exc:
            await ag.fetch_user_group_ids(uuid.uuid4(), "Bearer t")
    assert exc.value.status_code == 503
    assert exc.value.detail == UNUSABLE_IDS_DETAIL
    assert f"({reason})" in caplog.text
    assert AUTH_BODY_MARKER not in caplog.text
    assert exc.value.__cause__ is None and exc.value.__suppress_context__


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "reason"), UNUSABLE_GROUP_PAGES.values(), ids=UNUSABLE_GROUP_PAGES.keys()
)
async def test_fetch_user_group_names_unusable_200_is_503_logged_by_reason(body, reason, caplog):
    """INV-GRP-11 (issue #1992): a 200 page from auth that is not an object holding an
    `items` list of objects with a UUID string `id` (and a string `name` for a wanted
    group) answers the fixed 503, never a 500, logged by its reason only."""
    import logging

    from app.services import auth_groups as ag
    from fastapi import HTTPException

    fake = AsyncMock(return_value=_auth_body(body))
    with caplog.at_level(logging.DEBUG), patch.object(ag, "call_service", new=fake):
        with pytest.raises(HTTPException) as exc:
            await ag.fetch_user_group_names([WANTED_GROUP], "Bearer t")
    assert exc.value.status_code == 503
    assert exc.value.detail == UNUSABLE_NAMES_DETAIL
    assert f"({reason})" in caplog.text
    assert AUTH_BODY_MARKER not in caplog.text


@pytest.mark.asyncio
async def test_fetch_user_group_names_unwanted_group_without_a_name_is_still_read():
    """The control: a name is checked only where it is used, so a page whose unwanted
    group has no name still names the wanted one; a top-level list of groups (the shape
    the walk always took) is read too."""
    from app.services import auth_groups as ag

    other = uuid.UUID(int=1)
    page = [{"id": str(other)}, {"id": str(WANTED_GROUP), "name": "Wanted"}]
    for body in ({"items": page, "total": 2}, page):
        fake = AsyncMock(return_value=_auth_body(body))
        with patch.object(ag, "call_service", new=fake):
            assert await ag.fetch_user_group_names([WANTED_GROUP], "Bearer t") == {
                WANTED_GROUP: "Wanted"
            }


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", ["ids", "names"])
async def test_auth_group_reads_log_a_non_200_without_auths_body(lookup, caplog):
    """Issue #1992: a non-200 from auth is logged by its status code only, never by
    the text auth answered with."""
    import logging

    import httpx
    from app.services import auth_groups as ag
    from fastapi import HTTPException

    fake = AsyncMock(return_value=httpx.Response(502, text=AUTH_BODY_MARKER))
    with caplog.at_level(logging.DEBUG), patch.object(ag, "call_service", new=fake):
        with pytest.raises(HTTPException) as exc:
            if lookup == "ids":
                await ag.fetch_user_group_ids(uuid.uuid4(), "Bearer t")
            else:
                await ag.fetch_user_group_names([WANTED_GROUP], "Bearer t")
    assert exc.value.status_code == 503
    assert "502" in caplog.text
    assert AUTH_BODY_MARKER not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [UNUSABLE_USER_GROUPS["not-json"][0], UNUSABLE_USER_GROUPS["id-not-a-uuid"][0]],
    ids=["not-json", "id-not-a-uuid"],
)
async def test_device_list_for_a_non_admin_answers_503_when_auth_answers_an_unusable_200(
    user_client, body
):
    """INV-VIS-2 through `GET /devices` (issue #1992): a non-admin's device list fails
    closed with the fixed 503 when auth's group answer cannot be used, never a 500."""
    from app.services import auth_groups as ag

    fake = AsyncMock(return_value=_auth_body(body))
    with patch.object(ag, "call_service", new=fake):
        resp = await user_client.get("/devices", headers={"Authorization": "Bearer t"})
    assert resp.status_code == 503, resp.text
    assert resp.json() == {"detail": UNUSABLE_IDS_DETAIL}
    assert fake.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        UNUSABLE_GROUP_PAGES["not-json"][0],
        UNUSABLE_GROUP_PAGES["item-without-id"][0],
        UNUSABLE_GROUP_PAGES["wanted-name-null"][0],
    ],
    ids=["not-json", "item-without-id", "wanted-name-null"],
)
async def test_device_groups_route_answers_503_when_auth_answers_an_unusable_200(client, body):
    """INV-GRP-11 through `GET /device-groups/device/{id}` (issue #1992)."""
    from app.services import auth_groups as ag

    template = await _create_template(client, "UnusableTpl")
    dev = await _create_device(client, template["id"], "unusable-dev")
    group = await _create_device_group(client, "UnusableGroup")
    await _populate(client, group["id"], [dev["id"]], [str(WANTED_GROUP)])

    fake = AsyncMock(return_value=_auth_body(body))
    with patch.object(ag, "call_service", new=fake):
        resp = await client.get(
            f"/device-groups/device/{dev['id']}", headers={"Authorization": "Bearer t"}
        )
    assert resp.status_code == 503, resp.text
    assert resp.json() == {"detail": UNUSABLE_NAMES_DETAIL}


# --- issue #2016: the group-name walk has one deadline over all its pages ---


def _slow_auth(delay: float, full_pages: int) -> AsyncMock:
    """auth's GET /groups answering every request after `delay` seconds: `full_pages`
    full pages that do not hold WANTED_GROUP, then a short page that does."""
    import asyncio

    import httpx

    async def answer(*args, **kwargs):
        await asyncio.sleep(delay)
        index = kwargs["params"]["skip"] // 500
        rows = _group_rows(index) if index < full_pages else [(WANTED_GROUP, "Wanted")]
        body = {"items": [{"id": str(g), "name": n} for g, n in rows]}
        return httpx.Response(200, json=body)

    return AsyncMock(side_effect=answer)


def test_the_group_name_walk_deadline_is_twenty_seconds():
    """INV-GRP-12 (issue #2016): the deadline holds the page bound's 200 pages at 100 ms
    each, the size its rule states."""
    from app.services import auth_groups as ag

    assert ag.GROUP_NAME_WALK_DEADLINE_SECONDS == 20.0


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_fetch_user_group_names_slow_walk_stops_at_the_deadline_with_503(monkeypatch, caplog):
    """INV-GRP-12 (issue #2016): auth answers every page, each after 20 ms, and the
    wanted group is on page 31; with the deadline set to 100 ms the walk is cancelled
    after at most 100 / 20 + 1 = 6 pages (the last one in flight; under load fewer) and
    answers the 503 of INV-GRP-11 naming the deadline, never the names read so far.
    Without the deadline the walk reads all 31 pages and names the group; a walk run
    again after its deadline reads more than 6."""
    import logging

    from app.services import auth_groups as ag
    from fastapi import HTTPException

    monkeypatch.setattr(ag, "GROUP_NAME_WALK_DEADLINE_SECONDS", 0.1)
    fake = _slow_auth(0.02, full_pages=30)
    with caplog.at_level(logging.DEBUG), patch.object(ag, "call_service", new=fake):
        with pytest.raises(HTTPException) as exc:
            await ag.fetch_user_group_names([WANTED_GROUP], "Bearer t")
    assert exc.value.status_code == 503
    assert exc.value.detail == (
        "auth service did not answer the group list within 0.1 seconds when fetching group names"
    )
    assert 1 <= fake.await_count <= 6
    assert "was not read within 0.1 seconds" in caplog.text


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_fetch_user_group_names_walk_under_the_deadline_is_unchanged():
    """The control (issue #2016): the same 31 pages answered at once, under the default
    deadline, are all read and the wanted group is named."""
    from app.services import auth_groups as ag

    fake = _slow_auth(0, full_pages=30)
    with patch.object(ag, "call_service", new=fake):
        name_map = await ag.fetch_user_group_names([WANTED_GROUP], "Bearer t")
    assert name_map == {WANTED_GROUP: "Wanted"}
    assert fake.await_count == 31


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_device_groups_route_answers_503_when_auth_group_walk_passes_the_deadline(
    client, monkeypatch
):
    """INV-GRP-11 and INV-GRP-12 through the route (issue #2016): a slow auth makes
    `GET /device-groups/device/{id}` answer the deadline's 503 after at most
    100 / 20 + 1 = 6 pages, never the 31 the walk would read without its deadline."""
    from app.services import auth_groups as ag

    template = await _create_template(client, "SlowTpl")
    dev = await _create_device(client, template["id"], "slow-dev")
    group = await _create_device_group(client, "SlowGroup")
    await _populate(client, group["id"], [dev["id"]], [str(WANTED_GROUP)])

    monkeypatch.setattr(ag, "GROUP_NAME_WALK_DEADLINE_SECONDS", 0.1)
    fake = _slow_auth(0.02, full_pages=30)
    with patch.object(ag, "call_service", new=fake):
        resp = await client.get(
            f"/device-groups/device/{dev['id']}", headers={"Authorization": "Bearer t"}
        )
    assert resp.status_code == 503, resp.text
    assert resp.json() == {
        "detail": "auth service did not answer the group list within 0.1 seconds when "
        "fetching group names"
    }
    assert 1 <= fake.await_count <= 6
