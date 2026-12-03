"""Group-visibility gate on the three reads issue #718 skipped (issue #909).

`GET /device-groups/device/{id}`, `GET /devices/{id}/apply-jobs`, and
`GET /apply-jobs/{id}` now apply the same non-admin group-visibility gate as
`GET /devices/{id}` and the device_configs.py config-version reads (issue
#718): a device outside the caller's groups 404s with the identical detail
the caller's own unknown-id 404 uses, so none of the three can be used to
tell "hidden" from "absent". Admins stay unfiltered.

The same file pins the password masking on a non-admin's device and port reads
(INV-RED-1, INV-RED-4): two devices of two device templates, and two ports of two
port templates on one device, read through the real visibility resolution. Each
template declares as `password` a key the other declares as plain text, so every
row of every read, the second included, must mask exactly its own template's keys.

Follows the harness pattern from test_device_configs.py's group-visibility
tests (issue #718): one shared AsyncClient per phase, built directly rather
than via a fixture, with the identity override switched between phases
against the same app instance.
"""

import copy
import io
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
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


@pytest.fixture(autouse=True)
def _mock_minio():
    with (
        patch(
            "app.services.driver_service.upload_object",
            side_effect=lambda key, data, **_: _mock_storage.__setitem__(key, data),
        ),
        patch(
            "app.services.driver_service.delete_object",
            side_effect=lambda key: _mock_storage.pop(key, None),
        ),
    ):
        yield


_driver_counter = 0


async def _create_driver(ac: AsyncClient) -> str:
    global _driver_counter
    _driver_counter += 1
    resp = await ac.post(
        "/drivers",
        data={"name": f"Drv{_driver_counter}", "connection_type": "Management"},
        files={"file": ("d.zip", io.BytesIO(b"PK\x03\x04"), "application/zip")},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _create_template(ac: AsyncClient) -> str:
    driver_id = await _create_driver(ac)
    resp = await ac.post(
        "/templates",
        json={
            "name": f"Tpl{uuid.uuid4().hex[:6]}",
            "vendor": "V",
            "model": "M",
            "driver_id": driver_id,
            "sections": [
                {
                    "name": "General",
                    "fields": [{"key": "model", "label": "Model", "type": "string"}],
                }
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _create_device(ac: AsyncClient) -> str:
    template_id = await _create_template(ac)
    resp = await ac.post(
        "/devices",
        json={
            "name": f"dev-{uuid.uuid4().hex[:6]}",
            "template_id": template_id,
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "X"},
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _future(seconds: int = 60) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


async def _seed_device_with_job(ac: AsyncClient) -> tuple[str, str]:
    """As admin: create a device, a config version, and a scheduled apply
    job. Returns (device_id, job_id)."""
    device_id = await _create_device(ac)
    version = await ac.post(
        f"/devices/{device_id}/config-versions",
        json={"config": {"vlan": 100}},
    )
    assert version.status_code == 201, version.text
    version_id = version.json()["id"]
    job = await ac.post(
        f"/devices/{device_id}/config-versions/{version_id}/schedule",
        json={"scheduled_for": _future()},
    )
    assert job.status_code == 201, job.text
    return device_id, job.json()["id"]


async def _seed_grouped_device(ac: AsyncClient) -> tuple[str, str, str]:
    """As admin: create a device, a device group containing it, and a
    permission entry on the group. Returns (device_id, group_id, user_group_id)."""
    device_id = await _create_device(ac)
    group_resp = await ac.post(
        "/device-groups", json={"name": f"Grp{uuid.uuid4().hex[:6]}", "description": "d"}
    )
    assert group_resp.status_code == 201, group_resp.text
    group_id = group_resp.json()["id"]
    add_resp = await ac.post(
        f"/device-groups/{group_id}/devices/bulk", json={"device_ids": [device_id]}
    )
    assert add_resp.status_code == 200, add_resp.text
    user_group_id = str(uuid.uuid4())
    perm_resp = await ac.post(
        f"/device-groups/{group_id}/permissions/bulk",
        json={"user_group_ids": [user_group_id]},
    )
    assert perm_resp.status_code == 200, perm_resp.text
    return device_id, group_id, user_group_id


# --- Route table: the three previously-ungated reads (issue #909) ----------
#
# Each case supplies the request path (given a real device_id/job_id) and
# the exact unknown-id 404 detail that route already used before this fix,
# so the hidden-device case is checked against each route's OWN existing
# phrasing rather than a new one.

ROUTE_CASES = ["device_groups_device", "list_apply_jobs", "get_apply_job"]


def _case_for(route: str, device_id: str, job_id: str) -> tuple[str, str]:
    """Return (path, expected_404_detail_for_this_real_id) for a route case."""
    if route == "device_groups_device":
        return f"/device-groups/device/{device_id}", f"Device {device_id} not found"
    if route == "list_apply_jobs":
        return f"/devices/{device_id}/apply-jobs", "Device not found"
    if route == "get_apply_job":
        return f"/apply-jobs/{job_id}", "Apply job not found"
    raise AssertionError(route)


def _unknown_case_for(route: str) -> tuple[str, str]:
    """Return (path, expected_404_detail) for an id that does not exist at all."""
    unknown_id = str(uuid.uuid4())
    if route == "device_groups_device":
        return f"/device-groups/device/{unknown_id}", f"Device {unknown_id} not found"
    if route == "list_apply_jobs":
        return f"/devices/{unknown_id}/apply-jobs", "Device not found"
    if route == "get_apply_job":
        return f"/apply-jobs/{unknown_id}", "Apply job not found"
    raise AssertionError(route)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTE_CASES)
async def test_hidden_device_404_matches_unknown_id_404(route):
    """A non-admin outside the device's groups gets 404 with a detail that
    reuses the route's OWN unknown-id phrasing verbatim: no second phrasing
    is introduced for the hidden case."""
    app.dependency_overrides[get_db] = override_get_db
    try:
        app.dependency_overrides[get_current_user_payload] = override_admin
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            device_id, job_id = await _seed_device_with_job(ac)

        hidden_path, hidden_expected_detail = _case_for(route, device_id, job_id)
        unknown_path, unknown_expected_detail = _unknown_case_for(route)

        app.dependency_overrides[get_current_user_payload] = override_user
        with patch(
            "app.services.device_visibility._resolve_visible_device_ids",
            new=AsyncMock(return_value=set()),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                hidden_resp = await ac.get(hidden_path)
                unknown_resp = await ac.get(unknown_path)

        assert hidden_resp.status_code == 404
        assert unknown_resp.status_code == 404
        assert hidden_resp.json()["detail"] == hidden_expected_detail
        assert unknown_resp.json()["detail"] == unknown_expected_detail
        # For the plain-string routes the phrasing carries no id, so the two
        # details are not just same-template but literally byte-identical.
        if route != "device_groups_device":
            assert hidden_resp.json()["detail"] == unknown_resp.json()["detail"]
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTE_CASES)
async def test_non_admin_inside_groups_sees_same_body_as_admin(route):
    """A non-admin whose groups (per the mocked visibility resolver) cover
    the device sees exactly what an admin sees: the gate only changes the
    hidden case, never the visible one."""
    app.dependency_overrides[get_db] = override_get_db
    try:
        app.dependency_overrides[get_current_user_payload] = override_admin
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            device_id, job_id = await _seed_device_with_job(ac)
            path, _ = _case_for(route, device_id, job_id)
            admin_resp = await ac.get(path)
        assert admin_resp.status_code == 200

        app.dependency_overrides[get_current_user_payload] = override_user
        with patch(
            "app.services.device_visibility._resolve_visible_device_ids",
            new=AsyncMock(return_value={uuid.UUID(device_id)}),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                user_resp = await ac.get(path)
        assert user_resp.status_code == 200
        assert user_resp.json() == admin_resp.json()
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTE_CASES)
async def test_visibility_unavailable_fails_closed_503(route):
    """An auth-service outage while resolving the caller's visible devices
    must 503, never fall through to showing (or hiding) the device."""
    app.dependency_overrides[get_db] = override_get_db
    try:
        app.dependency_overrides[get_current_user_payload] = override_admin
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            device_id, job_id = await _seed_device_with_job(ac)
            path, _ = _case_for(route, device_id, job_id)

        app.dependency_overrides[get_current_user_payload] = override_user
        with patch(
            "app.services.device_visibility._resolve_visible_device_ids",
            new=AsyncMock(
                side_effect=HTTPException(
                    status_code=503, detail="auth service unreachable while fetching user groups"
                )
            ),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                resp = await ac.get(path)
        assert resp.status_code == 503
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTE_CASES)
async def test_admin_never_consults_visibility(route):
    """Admin reads never call the visibility resolver at all: patch it to
    blow up and prove the admin path short-circuits before it."""
    app.dependency_overrides[get_db] = override_get_db
    try:
        app.dependency_overrides[get_current_user_payload] = override_admin
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            device_id, job_id = await _seed_device_with_job(ac)
            path, _ = _case_for(route, device_id, job_id)

            with patch(
                "app.services.device_visibility._resolve_visible_device_ids",
                new=AsyncMock(side_effect=AssertionError("admin must not check visibility")),
            ):
                resp = await ac.get(path)
        assert resp.status_code == 200
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_device_groups_for_device_non_admin_visible_returns_group_data():
    """A non-admin covered by a real device-group/permission assignment (not
    just the mocked visibility resolver) sees the actual group and
    user-group data, matching what #392's admin-only tests already prove for
    admins."""
    app.dependency_overrides[get_db] = override_get_db
    ug_names = AsyncMock(return_value={})
    try:
        app.dependency_overrides[get_current_user_payload] = override_admin
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            device_id, group_id, user_group_id = await _seed_grouped_device(ac)
            ug_names.return_value = {uuid.UUID(user_group_id): "Network Engineers"}
            with patch("app.services.auth_groups.fetch_user_group_names", new=ug_names):
                admin_resp = await ac.get(f"/device-groups/device/{device_id}")
        assert admin_resp.status_code == 200
        assert len(admin_resp.json()) == 1
        assert admin_resp.json()[0]["id"] == group_id
        assert admin_resp.json()[0]["user_groups"][0]["user_group_name"] == "Network Engineers"

        app.dependency_overrides[get_current_user_payload] = override_user
        with (
            patch(
                "app.services.device_visibility._resolve_visible_device_ids",
                new=AsyncMock(return_value={uuid.UUID(device_id)}),
            ),
            patch("app.services.auth_groups.fetch_user_group_names", new=ug_names),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                user_resp = await ac.get(f"/device-groups/device/{device_id}")
        assert user_resp.status_code == 200
        assert user_resp.json() == admin_resp.json()
    finally:
        app.dependency_overrides.clear()


# --- Password values on a non-admin's device and port reads (INV-RED-1, INV-RED-4) ---
#
# Two device templates, and two port templates, each declaring as `password` a key
# its partner declares as plain text, so a password-key set reused across templates
# (or none at all), or a read that masks only its first row, shows. The non-admin's
# visibility is resolved for real: only the auth service's group lookup is faked,
# and it names a user group granted on a device group holding both devices.

_ACCESS_A = [
    {
        "name": "Access",
        "fields": [
            {"key": "login", "label": "Login", "type": "string"},
            {"key": "secret", "label": "Secret", "type": "password"},
            {"key": "token", "label": "Token", "type": "string"},
        ],
    }
]
_ACCESS_B = [
    {
        "name": "Access",
        "fields": [
            {"key": "secret", "label": "Secret", "type": "string"},
            {"key": "token", "label": "Token", "type": "password"},
        ],
    }
]
_PORT_FIELDS_A = [
    {
        "name": "Port",
        "fields": [
            {"key": "label", "label": "Label", "type": "string"},
            {"key": "port_pw", "label": "Port password", "type": "password"},
            {"key": "snmp", "label": "SNMP community", "type": "string"},
        ],
    }
]
_PORT_FIELDS_B = [
    {
        "name": "Port",
        "fields": [
            {"key": "port_pw", "label": "Port password", "type": "string"},
            {"key": "snmp", "label": "SNMP community", "type": "password"},
        ],
    }
]

_STORED = {
    "dev-a": {"login": "admin", "secret": "a-secret-value", "token": "a-token-is-text"},
    "dev-b": {"secret": "b-secret-is-text", "token": "b-token-value"},
}
_MASKED = {
    "dev-a": {"login": "admin", "secret": "********", "token": "a-token-is-text"},
    "dev-b": {"secret": "b-secret-is-text", "token": "********"},
}
_PORT_STORED = {
    "eth0": {"label": "uplink", "port_pw": "eth0-secret-value", "snmp": "eth0-snmp-is-text"},
    "eth1": {"port_pw": "eth1-pw-is-text", "snmp": "eth1-snmp-value"},
}
_PORT_MASKED = {
    "eth0": {"label": "uplink", "port_pw": "********", "snmp": "eth0-snmp-is-text"},
    "eth1": {"port_pw": "eth1-pw-is-text", "snmp": "********"},
}


async def _seed_two_template_page(ac: AsyncClient) -> dict:
    """As admin: two Management devices of two templates in one granted group, and
    two ports of two port templates on the first. Returns the ids and the granted
    user group."""
    driver_id = await _create_driver(ac)
    ids: dict = {}
    for name, sections in (("dev-a", _ACCESS_A), ("dev-b", _ACCESS_B)):
        tpl = await ac.post(
            "/templates",
            json={
                "name": f"Tpl {name}",
                "vendor": "V",
                "model": "M",
                "driver_id": driver_id,
                "sections": sections,
            },
        )
        assert tpl.status_code == 201, tpl.text
        dev = await ac.post(
            "/devices",
            json={
                "name": name,
                "template_id": tpl.json()["id"],
                "topology_type": "PHYSICAL",
                "field_data": _STORED[name],
            },
        )
        assert dev.status_code == 201, dev.text
        ids[name] = dev.json()["id"]
    for name, sections in (("eth0", _PORT_FIELDS_A), ("eth1", _PORT_FIELDS_B)):
        port_tpl = await ac.post(
            "/templates",
            json={"name": f"Port tpl {name}", "template_type": "port", "sections": sections},
        )
        assert port_tpl.status_code == 201, port_tpl.text
        port = await ac.post(
            f"/devices/{ids['dev-a']}/ports",
            json={
                "name": name,
                "template_id": port_tpl.json()["id"],
                "field_data": _PORT_STORED[name],
            },
        )
        assert port.status_code == 201, port.text
        ids[name] = port.json()["id"]
    group = await ac.post("/device-groups", json={"name": "Granted"})
    assert group.status_code == 201, group.text
    added = await ac.post(
        f"/device-groups/{group.json()['id']}/devices/bulk",
        json={"device_ids": [ids["dev-a"], ids["dev-b"]]},
    )
    assert added.status_code == 200, added.text
    ids["user_group"] = str(uuid.uuid4())
    granted = await ac.post(
        f"/device-groups/{group.json()['id']}/permissions/bulk",
        json={"user_group_ids": [ids["user_group"]]},
    )
    assert granted.status_code == 200, granted.text
    return ids


async def _reads(ac: AsyncClient, ids: dict) -> dict:
    """Every device and port read a non-admin has, by name: the field_data each
    answers."""
    headers = {"Authorization": "Bearer t"}
    listed = await ac.get("/devices", headers=headers)
    assert listed.status_code == 200, listed.text
    batch = await ac.post(
        "/devices/batch", json={"device_ids": [ids["dev-a"], ids["dev-b"]]}, headers=headers
    )
    assert batch.status_code == 200, batch.text
    out = {
        "list": {d["name"]: d["field_data"] for d in listed.json()["items"]},
        "batch": {d["name"]: d["field_data"] for d in batch.json()["items"]},
    }
    for name in ("dev-a", "dev-b"):
        single = await ac.get(f"/devices/{ids[name]}", headers=headers)
        assert single.status_code == 200, single.text
        out.setdefault("single", {})[name] = single.json()["field_data"]
    ports = await ac.get(f"/devices/{ids['dev-a']}/ports", headers=headers)
    assert ports.status_code == 200, ports.text
    assert len(ports.json()) == 2
    out["port list"] = {p["name"]: p["field_data"] for p in ports.json()}
    for name in ("eth0", "eth1"):
        port = await ac.get(f"/ports/{ids[name]}", headers=headers)
        assert port.status_code == 200, port.text
        out.setdefault("port", {})[name] = port.json()["field_data"]
    return out


@pytest.mark.asyncio
async def test_every_non_admin_read_masks_each_devices_own_password_fields():
    """The list, the batch, the single read, the port list, and the single port all
    mask exactly the keys the row's own template declares as `password`, on both
    rows of each; the admin reads of the same rows hold the values in clear, so
    there was something to mask."""
    app.dependency_overrides[get_db] = override_get_db
    try:
        app.dependency_overrides[get_current_user_payload] = override_admin
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            ids = await _seed_two_template_page(ac)
            admin = await _reads(ac, ids)
        assert admin == {
            "list": _STORED,
            "batch": _STORED,
            "single": _STORED,
            "port list": _PORT_STORED,
            "port": _PORT_STORED,
        }

        app.dependency_overrides[get_current_user_payload] = override_user
        with patch(
            "app.services.auth_groups.fetch_user_group_ids",
            new=AsyncMock(return_value=[uuid.UUID(ids["user_group"])]),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                user = await _reads(ac, ids)
        assert user == {
            "list": _MASKED,
            "batch": _MASKED,
            "single": _MASKED,
            "port list": _PORT_MASKED,
            "port": _PORT_MASKED,
        }
    finally:
        app.dependency_overrides.clear()


def test_password_field_keys_of_no_template_or_no_sections_is_the_empty_set():
    """The helper's contract for a row whose template is absent or declares no
    sections: an empty set, never None and never an error."""
    from app.models.template import DeviceTemplate
    from app.services.field_redaction import password_field_keys

    for template in (None, DeviceTemplate(sections=None), DeviceTemplate(sections=[])):
        keys = password_field_keys(template)
        assert isinstance(keys, set)
        assert keys == set()


def test_password_field_keys_names_only_password_typed_keys():
    from app.models.template import DeviceTemplate
    from app.services.field_redaction import password_field_keys

    template = DeviceTemplate(
        sections=[
            *_ACCESS_A,
            "not a section",
            {"name": "odd", "fields": ["not a field", {"type": "password"}]},
            {"name": "more", "fields": [{"key": "enable", "type": "password"}]},
        ]
    )
    assert password_field_keys(template) == {"secret", "enable"}


@pytest.mark.asyncio
async def test_masking_follows_the_template_as_it_is_now():
    """INV-RED-4: a key the template declares as text is returned as stored; once the
    template is updated to declare it `password`, the same stored value is masked on
    the next read, with no write to the device."""
    app.dependency_overrides[get_db] = override_get_db
    try:
        app.dependency_overrides[get_current_user_payload] = override_admin
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            ids = await _seed_two_template_page(ac)
            device = (await ac.get(f"/devices/{ids['dev-a']}")).json()
        as_text = {"login": "admin", "secret": "a-secret-value", "token": "a-token-is-text"}

        async def user_read() -> dict:
            app.dependency_overrides[get_current_user_payload] = override_user
            with patch(
                "app.services.auth_groups.fetch_user_group_ids",
                new=AsyncMock(return_value=[uuid.UUID(ids["user_group"])]),
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as ac:
                    resp = await ac.get(f"/devices/{ids['dev-a']}", headers={"Authorization": "t"})
            assert resp.status_code == 200, resp.text
            return resp.json()["field_data"]

        assert await user_read() == {**as_text, "secret": "********"}

        app.dependency_overrides[get_current_user_payload] = override_admin
        sections = copy.deepcopy(_ACCESS_A)
        sections[0]["fields"][2]["type"] = "password"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            updated = await ac.put(
                f"/templates/{device['template_id']}", json={"sections": sections}
            )
        assert updated.status_code == 200, updated.text

        assert await user_read() == {**as_text, "secret": "********", "token": "********"}
    finally:
        app.dependency_overrides.clear()
