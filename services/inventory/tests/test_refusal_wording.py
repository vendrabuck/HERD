"""Inventory refusals answer exactly their status and their fixed detail.

A status-only assertion passes for the wrong refusal, and ``Not Found`` is the
framework's own default text, so each case below asserts the whole body. The
details are product wording a client reads; each kind of refusal has ONE table
here, so an intended wording change is one edit:

- ``_UNKNOWN_ID_CASES``: an id that does not exist, on every route with a path id
  that refuses an unknown one, as an admin (INV-DEV-8, INV-DEL-1, INV-INT-2,
  INV-STATUS-5, INV-DYN-7, INV-PORT-3, INV-TPL-15, INV-HYP-8, INV-GRP-10,
  CFG-AUTH-5, CFG-AUTH-8, CFG-VER-7, CFG-VER-14, CFG-JOB-9, CFG-JOB-10); the routes
  with a path id that answer an unknown one without a refusal are listed in
  ``_UNKNOWN_ID_NOT_REFUSED``, and a test checks the two lists against the OpenAPI
  document;
- ``_INTERNAL_ROUTES``: every route that declares ``X-Internal-Token`` as a header
  parameter, with a wrong token (INV-INT-1), checked against the OpenAPI document
  so a new route of that kind cannot be left out;
- the non-admin device-scoped reads: a hidden device or port answers the same
  body as an unknown one (INV-VIS-6, INV-PORT-2), and so does a token subject that
  is not a UUID (INV-VIS-7);
- ``_CONFLICT_CASES``: the 409 duplicate-name texts (INV-DEV-1, INV-TPL-3,
  INV-DRV-8, INV-HYP-2, INV-GRP-2);
- the race paths, where the row is gone between the read and the write;
- the cancel, restore, upload, template, and upstream texts (CFG-JOB-10,
  CFG-VER-13, INV-DRV-3, INV-TPL-5, INV-VIS-3).

Harness: the per-file pattern (own in-memory engine, dependency overrides,
mocked MinIO, secrets, delete guard, reservations guard, and execution's
published-schema read). Rows are seeded on demand, only those a case names.
"""

import io
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device_config_apply_job import DeviceConfigApplyJob
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"
engine = create_async_engine(TEST_DATABASE_URL, echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

ADMIN = {"sub": "00000000-0000-0000-0000-000000000001", "username": "admin", "role": "admin"}
USER = {"sub": "00000000-0000-0000-0000-000000000002", "username": "viewer", "role": "user"}
BAD_SUB_USER = {"sub": "not-a-uuid", "username": "viewer", "role": "user"}

TOKEN = {"X-Internal-Token": "test-token"}
WRONG_TOKEN = {"X-Internal-Token": "not-the-token"}
BEARER = {"Authorization": "Bearer t"}


async def override_get_db():
    async with TestSessionLocal() as session:
        yield session


_storage: dict[str, bytes] = {}


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    _storage.clear()
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(autouse=True)
def _mock_upstreams():
    """MinIO, the secrets check of a hypervisor write, the device delete guard, the
    restore's reservations guard, and execution's published config schema (read on a
    config-version write) answer as a healthy stack would, so no case makes a
    network call; a test that needs another answer patches its own."""
    with (
        patch(
            "app.services.driver_service.upload_object",
            side_effect=lambda key, data, **_: _storage.__setitem__(key, data),
        ),
        patch(
            "app.services.driver_service.delete_object",
            side_effect=lambda key: _storage.pop(key, None),
        ),
        patch("app.services.hypervisor_service.validate_secret_exists", new=AsyncMock()),
        patch("app.routers.devices.assert_device_deletable", new=AsyncMock()),
        patch(
            "app.routers.device_configs.find_blocking_reservations_for_device",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "app.routers.device_configs.published_schema_for_device",
            new=AsyncMock(return_value=None),
        ),
    ):
        yield


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def _as(payload: dict) -> None:
    app.dependency_overrides[get_current_user_payload] = lambda: payload


def _future() -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()


_SECTIONS = [{"name": "General", "fields": [{"key": "model", "label": "Model", "type": "string"}]}]


class World:
    """The rows a case names, created through the API on first use and cached.

    Every name is distinct, so a conflict case knows the exact name its 409
    quotes."""

    def __init__(self, client: AsyncClient) -> None:
        self.client = client
        self.ids: dict[str, str] = {"unknown": str(uuid.uuid4())}

    async def get(self, name: str) -> str:
        if name not in self.ids:
            self.ids[name] = await getattr(self, f"_make_{name}")()
        return self.ids[name]

    async def fill(self, text: str) -> str:
        for name in set(re.findall(r"{(\w+)}", text)):
            text = text.replace("{" + name + "}", await self.get(name))
        return text

    async def _driver_named(self, name: str) -> str:
        resp = await self.client.post(
            "/drivers",
            data={"name": name, "connection_type": "Management"},
            files={"file": ("d.zip", io.BytesIO(b"PK\x03\x04"), "application/zip")},
        )
        assert resp.status_code == 201, resp.text
        return resp.json()["id"]

    async def _make_driver(self) -> str:
        return await self._driver_named("Drv One")

    async def _make_driver2(self) -> str:
        return await self._driver_named("Drv Two")

    async def _template_named(self, name: str) -> str:
        resp = await self.client.post(
            "/templates",
            json={
                "name": name,
                "vendor": "V",
                "model": "M",
                "driver_id": await self.get("driver"),
                "sections": _SECTIONS,
            },
        )
        assert resp.status_code == 201, resp.text
        return resp.json()["id"]

    async def _make_template(self) -> str:
        return await self._template_named("Tpl One")

    async def _make_template2(self) -> str:
        return await self._template_named("Tpl Two")

    async def _make_port_template(self) -> str:
        resp = await self.client.post(
            "/templates",
            json={"name": "Port Tpl", "template_type": "port", "sections": _SECTIONS},
        )
        assert resp.status_code == 201, resp.text
        return resp.json()["id"]

    async def _device_named(self, name: str) -> str:
        resp = await self.client.post(
            "/devices",
            json={
                "name": name,
                "template_id": await self.get("template"),
                "topology_type": "PHYSICAL",
                "field_data": {"model": "X"},
            },
        )
        assert resp.status_code == 201, resp.text
        return resp.json()["id"]

    async def _make_device(self) -> str:
        return await self._device_named("dev-one")

    async def _make_device2(self) -> str:
        return await self._device_named("dev-two")

    async def _make_port(self) -> str:
        resp = await self.client.post(
            f"/devices/{await self.get('device')}/ports",
            json={"name": "eth0", "template_id": await self.get("port_template")},
        )
        assert resp.status_code == 201, resp.text
        return resp.json()["id"]

    async def _make_version(self) -> str:
        resp = await self.client.post(
            f"/devices/{await self.get('device')}/config-versions", json={"config": {"vlan": 10}}
        )
        assert resp.status_code == 201, resp.text
        return resp.json()["id"]

    async def _make_job(self) -> str:
        """A pending job the admin scheduled."""
        resp = await self.client.post(
            f"/devices/{await self.get('device')}/config-versions/{await self.get('version')}"
            "/schedule",
            json={"scheduled_for": _future()},
        )
        assert resp.status_code == 201, resp.text
        return resp.json()["id"]

    async def _group_named(self, name: str) -> str:
        resp = await self.client.post("/device-groups", json={"name": name})
        assert resp.status_code == 201, resp.text
        return resp.json()["id"]

    async def _make_group(self) -> str:
        return await self._group_named("Lab A")

    async def _make_group2(self) -> str:
        return await self._group_named("Lab B")

    async def _hypervisor_named(self, name: str) -> str:
        resp = await self.client.post(
            "/hypervisors",
            json={
                "name": name,
                "endpoint": "https://hv.example:8006",
                "hypervisor_type": "proxmox",
                "secret_id": str(uuid.uuid4()),
            },
        )
        assert resp.status_code == 201, resp.text
        return resp.json()["id"]

    async def _make_hypervisor(self) -> str:
        return await self._hypervisor_named("hv-one")

    async def _make_hypervisor2(self) -> str:
        return await self._hypervisor_named("hv-two")


@pytest.fixture
async def world(client):
    return World(client)


async def _send(world: World, method: str, path: str, **kwargs) -> httpx.Response:
    path = await world.fill(path)
    if "json" in kwargs:
        body = kwargs["json"]
        body = body() if callable(body) else body
        kwargs["json"] = json.loads(await world.fill(json.dumps(body)))
    if callable(kwargs.get("files")):
        kwargs["files"] = kwargs["files"]()
    if "params" in kwargs:
        kwargs["params"] = {k: await world.fill(v) for k, v in kwargs["params"].items()}
    return await world.client.request(method, path, **kwargs)


# --- 404 for an id that does not exist -----------------------------------------------

_DEVICE = "Device not found"
_PORT = "Port not found"
_TEMPLATE = "Template not found"
_HYPERVISOR = "Hypervisor not found"
_GROUP = "Device group not found"
_DRIVER = "Driver package not found"
_JOB = "Apply job not found"
_VERSION = "Config version not found"


def _file() -> dict:
    return {"file": ("d.zip", io.BytesIO(b"PK\x03\x04"), "application/zip")}


_FILE = {"files": _file}

# (id, method, path, request kwargs, detail). {unknown} is an id no row has; the other
# names are rows the World seeds.
_UNKNOWN_ID_CASES = [
    ("device-get", "GET", "/devices/{unknown}", {}, _DEVICE),
    ("device-put", "PUT", "/devices/{unknown}", {"json": {"name": "renamed"}}, _DEVICE),
    ("device-delete", "DELETE", "/devices/{unknown}", {}, _DEVICE),
    ("device-internal-get", "GET", "/devices/{unknown}/internal", {"headers": TOKEN}, _DEVICE),
    (
        "device-internal-delete",
        "DELETE",
        "/devices/{unknown}/internal",
        {"headers": TOKEN},
        _DEVICE,
    ),
    (
        "device-status",
        "POST",
        "/devices/{unknown}/status",
        {"headers": TOKEN, "json": {"status": "AVAILABLE"}},
        _DEVICE,
    ),
    (
        "port-create",
        "POST",
        "/devices/{unknown}/ports",
        {"json": {"name": "eth0", "template_id": "{port_template}"}},
        _DEVICE,
    ),
    (
        "ports-bulk-create",
        "POST",
        "/devices/{unknown}/ports/bulk",
        {
            "json": {
                "name_prefix": "eth",
                "starting_index": 0,
                "instances": 2,
                "template_id": "{port_template}",
            }
        },
        _DEVICE,
    ),
    ("port-get", "GET", "/ports/{unknown}", {}, _PORT),
    ("port-put", "PUT", "/ports/{unknown}", {"json": {"name": "eth9"}}, _PORT),
    ("port-delete", "DELETE", "/ports/{unknown}", {}, _PORT),
    ("template-get", "GET", "/templates/{unknown}", {}, _TEMPLATE),
    ("template-internal", "GET", "/templates/{unknown}/internal", {"headers": TOKEN}, _TEMPLATE),
    ("template-put", "PUT", "/templates/{unknown}", {"json": {"name": "renamed"}}, _TEMPLATE),
    ("template-delete", "DELETE", "/templates/{unknown}", {}, _TEMPLATE),
    ("hypervisor-get", "GET", "/hypervisors/{unknown}", {}, _HYPERVISOR),
    (
        "hypervisor-internal",
        "GET",
        "/hypervisors/{unknown}/internal",
        {"headers": TOKEN},
        _HYPERVISOR,
    ),
    ("hypervisor-put", "PUT", "/hypervisors/{unknown}", {"json": {"name": "hv-x"}}, _HYPERVISOR),
    ("hypervisor-delete", "DELETE", "/hypervisors/{unknown}", {}, _HYPERVISOR),
    ("group-get", "GET", "/device-groups/{unknown}", {}, _GROUP),
    ("group-put", "PUT", "/device-groups/{unknown}", {"json": {"name": "Lab X"}}, _GROUP),
    ("group-delete", "DELETE", "/device-groups/{unknown}", {}, _GROUP),
    (
        "group-add-devices",
        "POST",
        "/device-groups/{unknown}/devices/bulk",
        {"json": {"device_ids": []}},
        _GROUP,
    ),
    (
        "group-remove-devices",
        "POST",
        "/device-groups/{unknown}/devices/bulk-remove",
        {"json": {"device_ids": []}},
        _GROUP,
    ),
    (
        "group-add-grants",
        "POST",
        "/device-groups/{unknown}/permissions/bulk",
        {"json": {"user_group_ids": []}},
        _GROUP,
    ),
    (
        "group-remove-grants",
        "POST",
        "/device-groups/{unknown}/permissions/bulk-remove",
        {"json": {"user_group_ids": []}},
        _GROUP,
    ),
    (
        "groups-of-device",
        "GET",
        "/device-groups/device/{unknown}",
        {},
        "Device {unknown} not found",
    ),
    ("driver-get", "GET", "/drivers/{unknown}", {}, _DRIVER),
    ("driver-schema", "GET", "/drivers/{unknown}/config-schema", {}, _DRIVER),
    ("driver-put", "PUT", "/drivers/{unknown}", {"json": {"name": "Drv X"}}, _DRIVER),
    ("driver-file", "PUT", "/drivers/{unknown}/file", _FILE, _DRIVER),
    ("driver-download", "GET", "/drivers/{unknown}/download", {}, _DRIVER),
    (
        "driver-internal-download",
        "GET",
        "/drivers/{unknown}/internal-download",
        {"headers": TOKEN},
        _DRIVER,
    ),
    ("driver-delete", "DELETE", "/drivers/{unknown}", {}, _DRIVER),
    ("job-get", "GET", "/apply-jobs/{unknown}", {}, _JOB),
    ("job-cancel", "DELETE", "/apply-jobs/{unknown}", {}, _JOB),
    ("job-confirm", "POST", "/apply-jobs/{unknown}/confirm", {}, _JOB),
    ("device-jobs", "GET", "/devices/{unknown}/apply-jobs", {}, _DEVICE),
    (
        "schedule-device",
        "POST",
        "/devices/{unknown}/config-versions/{unknown}/schedule",
        {"json": lambda: {"scheduled_for": _future()}},
        _DEVICE,
    ),
    ("versions-list", "GET", "/devices/{unknown}/config-versions", {}, _DEVICE),
    (
        "versions-diff-device",
        "GET",
        "/devices/{unknown}/config-versions/diff",
        {"params": {"from": "{unknown}", "to": "{unknown}"}},
        _DEVICE,
    ),
    ("version-get-device", "GET", "/devices/{unknown}/config-versions/{unknown}", {}, _DEVICE),
    (
        "version-latest-internal",
        "GET",
        "/devices/{unknown}/config-versions/latest/internal",
        {"headers": TOKEN},
        _DEVICE,
    ),
    (
        "version-create",
        "POST",
        "/devices/{unknown}/config-versions",
        {"json": {"config": {"vlan": 1}}},
        _DEVICE,
    ),
    (
        "version-restore-device",
        "POST",
        "/devices/{unknown}/config-versions/{unknown}/restore",
        {"json": {}},
        _DEVICE,
    ),
    (
        "version-apply-device",
        "POST",
        "/devices/{unknown}/config-versions/{unknown}/apply",
        {},
        _DEVICE,
    ),
    # A real device, a version id that is unknown or belongs to another device.
    ("version-get", "GET", "/devices/{device}/config-versions/{unknown}", {}, _VERSION),
    (
        "version-of-another-device",
        "GET",
        "/devices/{device2}/config-versions/{version}",
        {},
        _VERSION,
    ),
    (
        "versions-diff-from",
        "GET",
        "/devices/{device}/config-versions/diff",
        {"params": {"from": "{unknown}", "to": "{version}"}},
        _VERSION,
    ),
    (
        "versions-diff-to",
        "GET",
        "/devices/{device}/config-versions/diff",
        {"params": {"from": "{version}", "to": "{unknown}"}},
        _VERSION,
    ),
    (
        "version-restore",
        "POST",
        "/devices/{device}/config-versions/{unknown}/restore",
        {"json": {}},
        _VERSION,
    ),
    ("version-apply", "POST", "/devices/{device}/config-versions/{unknown}/apply", {}, _VERSION),
    (
        "schedule-version",
        "POST",
        "/devices/{device}/config-versions/{unknown}/schedule",
        {"json": lambda: {"scheduled_for": _future()}},
        _VERSION,
    ),
]


# Routes with a path id that answer an unknown id without a refusal, as an admin:
# (method, path, request kwargs). Each reads rows keyed by the id and finds none.
_UNKNOWN_ID_NOT_REFUSED = [
    ("GET", "/devices/{device_id}/ports", {}),
    ("GET", "/devices/{device_id}/apply-jobs/internal", {"headers": TOKEN}),
    ("GET", "/hypervisors/by-secret/{secret_id}/internal", {"headers": TOKEN}),
    # The hold read says a gone template in its 200 body (`template_found`), never 404.
    ("GET", "/templates/{template_id}/recipe-hold/{hypervisor_id}/internal", {"headers": TOKEN}),
    # A request with no device is a null `device_id` in a 200 body, never 404.
    ("POST", "/devices/internal/requests/{request_id}/close", {"headers": TOKEN}),
]


def _shape(method: str, path: str) -> tuple[str, str]:
    return method.upper(), re.sub(r"{\w+}", "{}", path)


def test_the_unknown_id_tables_name_every_route_with_a_path_id():
    """Read from the OpenAPI document: a new route with a path id fails here until
    one of the two tables names it."""
    with_an_id = {
        _shape(method, path)
        for path, operations in app.openapi()["paths"].items()
        if "{" in path
        for method in operations
    }
    refused = {_shape(case[1], case[2]) for case in _UNKNOWN_ID_CASES}
    not_refused = {_shape(method, path) for method, path, _ in _UNKNOWN_ID_NOT_REFUSED}
    assert refused.isdisjoint(not_refused)
    assert refused | not_refused == with_an_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, path, kwargs",
    _UNKNOWN_ID_NOT_REFUSED,
    ids=[f"{m} {p}" for m, p, _ in _UNKNOWN_ID_NOT_REFUSED],
)
async def test_the_routes_that_do_not_refuse_an_unknown_id_answer_200(world, method, path, kwargs):
    resp = await _send(world, method, re.sub(r"{\w+}", "{unknown}", path), **dict(kwargs))
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, path, kwargs, detail",
    [case[1:] for case in _UNKNOWN_ID_CASES],
    ids=[case[0] for case in _UNKNOWN_ID_CASES],
)
async def test_an_unknown_id_answers_404_with_its_fixed_detail(world, method, path, kwargs, detail):
    resp = await _send(world, method, path, **dict(kwargs))
    assert (resp.status_code, resp.json()) == (404, {"detail": await world.fill(detail)})


@pytest.mark.asyncio
async def test_an_unknown_device_delete_answers_404_before_the_guard_asks_anyone(world):
    """INV-DEL-1: the delete guard asks reservations and cabling; an unknown id must
    not reach it, so a guard that could not answer cannot turn the 404 into a 503."""
    guard = AsyncMock(side_effect=AssertionError("the guard must not be asked"))
    with patch("app.routers.devices.assert_device_deletable", new=guard):
        resp = await world.client.delete(f"/devices/{uuid.uuid4()}")
    assert (resp.status_code, resp.json()) == (404, {"detail": _DEVICE})
    guard.assert_not_awaited()


# --- 403 for a wrong internal token --------------------------------------------------

# Every route that declares X-Internal-Token as a header parameter, with a body the
# schema accepts, so the token check is what answers. The completeness test below
# compares this list with the OpenAPI document.
_INTERNAL_ROUTES = [
    ("POST", "/devices/internal", {"template_id": "{unknown}", "reservation_id": "{unknown}"}),
    ("POST", "/devices/internal/requests/{request_id}/close", None),
    ("GET", "/devices/health-config", None),
    ("POST", "/devices/resolve-by-name", {"names": ["dev-one"]}),
    ("POST", "/internal/devices/batch", {"device_ids": ["{unknown}"]}),
    ("GET", "/devices/{device_id}/internal", None),
    ("DELETE", "/devices/{device_id}/internal", None),
    ("POST", "/devices/{device_id}/status", {"status": "AVAILABLE"}),
    ("POST", "/devices/status/batch", {"device_ids": ["{unknown}"], "status": "AVAILABLE"}),
    ("GET", "/hypervisors/{hypervisor_id}/internal", None),
    ("GET", "/hypervisors/by-secret/{secret_id}/internal", None),
    ("GET", "/templates/{template_id}/internal", None),
    ("GET", "/templates/{template_id}/recipe-hold/{hypervisor_id}/internal", None),
    ("GET", "/drivers/{driver_id}/internal-download", None),
    ("GET", "/devices/{device_id}/apply-jobs/internal", None),
    ("GET", "/devices/{device_id}/config-versions/latest/internal", None),
]


def test_the_internal_route_table_names_every_route_that_takes_the_token():
    """Read from the OpenAPI document, so a new internal route fails here until the
    table names it. Limit: the document lists a header only when the route declares
    it as a parameter (``Header(...)``); a route that read the token from
    ``request.headers`` itself would not appear, and this test would not see it."""
    guarded = {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        for method, operation in operations.items()
        if any(
            p["in"] == "header" and p["name"].lower() == "x-internal-token"
            for p in operation.get("parameters", [])
        )
    }
    assert guarded == {(method, path) for method, path, _ in _INTERNAL_ROUTES}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, path, body",
    _INTERNAL_ROUTES,
    ids=[f"{m} {p}" for m, p, _ in _INTERNAL_ROUTES],
)
async def test_a_wrong_internal_token_answers_403_invalid_internal_token(world, method, path, body):
    concrete = re.sub(r"{\w+}", "{unknown}", path)
    kwargs = {"headers": WRONG_TOKEN}
    if body is not None:
        kwargs["json"] = body
    resp = await _send(world, method, concrete, **kwargs)
    assert (resp.status_code, resp.json()) == (403, {"detail": "Invalid internal token"})


# --- a non-admin's device-scoped reads: hidden reads as unknown ----------------------

# (id, path of the real row, path of an unknown one, detail)
_NON_ADMIN_READS = [
    ("device", "/devices/{device}", "/devices/{unknown}", _DEVICE),
    ("device-ports", "/devices/{device}/ports", "/devices/{unknown}/ports", _DEVICE),
    ("port", "/ports/{port}", "/ports/{unknown}", _PORT),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "real, unknown, detail",
    [case[1:] for case in _NON_ADMIN_READS],
    ids=[case[0] for case in _NON_ADMIN_READS],
)
async def test_a_hidden_row_answers_the_body_of_an_unknown_one(world, real, unknown, detail):
    """INV-VIS-6, INV-PORT-2: through the real visibility resolution, a user in no
    group gets the unknown-id body, byte for byte, for a row that exists."""
    real_path = await world.fill(real)
    _as(USER)
    with patch("app.services.auth_groups.fetch_user_group_ids", new=AsyncMock(return_value=[])):
        hidden = await world.client.get(real_path, headers=BEARER)
        absent = await _send(world, "GET", unknown, headers=BEARER)
    assert (hidden.status_code, hidden.json()) == (404, {"detail": detail})
    assert (absent.status_code, absent.content) == (404, hidden.content)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "real, unknown, detail",
    [case[1:] for case in _NON_ADMIN_READS],
    ids=[case[0] for case in _NON_ADMIN_READS],
)
async def test_a_token_subject_that_is_not_a_uuid_reads_as_unknown(world, real, unknown, detail):
    """INV-VIS-7: a malformed subject cannot be resolved to groups, so the read
    fails closed with the route's own unknown-id body, never a 500 and never the
    row."""
    real_path = await world.fill(real)
    _as(BAD_SUB_USER)
    resp = await world.client.get(real_path, headers=BEARER)
    assert (resp.status_code, resp.json()) == (404, {"detail": detail})


# --- 409 duplicate names -------------------------------------------------------------

_DRIVER_FORM = {"connection_type": "Management"}

# (id, method, path, request kwargs, detail); each renames or creates onto a name the
# World already holds.
_CONFLICT_CASES = [
    (
        "device-create",
        "POST",
        "/devices",
        {
            "json": {
                "name": "dev-one",
                "template_id": "{template}",
                "topology_type": "PHYSICAL",
                "field_data": {"model": "X"},
                "_seed": "{device}",
            }
        },
        "Device with name 'dev-one' already exists",
    ),
    (
        "device-rename",
        "PUT",
        "/devices/{device2}",
        {"json": {"name": "dev-one", "_seed": "{device}"}},
        "Device with name 'dev-one' already exists",
    ),
    (
        "template-create",
        "POST",
        "/templates",
        {
            "json": {
                "name": "Tpl One",
                "vendor": "V",
                "model": "M",
                "driver_id": "{driver}",
                "sections": _SECTIONS,
                "_seed": "{template}",
            }
        },
        "Template with name 'Tpl One' already exists",
    ),
    (
        "template-rename",
        "PUT",
        "/templates/{template2}",
        {"json": {"name": "Tpl One", "_seed": "{template}"}},
        "Template with name 'Tpl One' already exists",
    ),
    (
        "driver-create",
        "POST",
        "/drivers",
        {"data": {**_DRIVER_FORM, "name": "Drv One"}, **_FILE, "seed": "driver"},
        "Driver with name 'Drv One' already exists",
    ),
    (
        "driver-rename",
        "PUT",
        "/drivers/{driver2}",
        {"json": {"name": "Drv One", "_seed": "{driver}"}},
        "Driver with name 'Drv One' already exists",
    ),
    (
        "hypervisor-create",
        "POST",
        "/hypervisors",
        {
            "json": {
                "name": "hv-one",
                "endpoint": "https://hv2.example:8006",
                "hypervisor_type": "proxmox",
                "secret_id": "{unknown}",
                "_seed": "{hypervisor}",
            }
        },
        "Hypervisor with name 'hv-one' already exists",
    ),
    (
        "hypervisor-rename",
        "PUT",
        "/hypervisors/{hypervisor2}",
        {"json": {"name": "hv-one", "_seed": "{hypervisor}"}},
        "Hypervisor with name 'hv-one' already exists",
    ),
    (
        "group-create",
        "POST",
        "/device-groups",
        {"json": {"name": "Lab A", "_seed": "{group}"}},
        "Device group 'Lab A' already exists",
    ),
    (
        "group-rename",
        "PUT",
        "/device-groups/{group2}",
        {"json": {"name": "Lab A", "_seed": "{group}"}},
        "Device group 'Lab A' already exists",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, path, kwargs, detail",
    [case[1:] for case in _CONFLICT_CASES],
    ids=[case[0] for case in _CONFLICT_CASES],
)
async def test_a_taken_name_answers_409_naming_it(world, method, path, kwargs, detail):
    kwargs = dict(kwargs)
    # `_seed` (or `seed`) names the row holding the name; it is created first and
    # never sent.
    if "seed" in kwargs:
        await world.get(kwargs.pop("seed"))
    if "json" in kwargs:
        body = dict(kwargs["json"])
        await world.fill(body.pop("_seed"))
        kwargs["json"] = body
    resp = await _send(world, method, path, **kwargs)
    assert (resp.status_code, resp.json()) == (409, {"detail": detail})


# --- the row is gone between the read and the write ----------------------------------


@pytest.mark.asyncio
async def test_a_device_deleted_after_the_guard_answers_404(world):
    """INV-DEL-7: the device was read and the guard passed, but the delete found no
    row (a concurrent delete won): the answer is the unknown-device 404, not a
    204."""
    device_id = await world.get("device")
    with patch("app.routers.devices.delete_device", new=AsyncMock(return_value=False)):
        resp = await world.client.delete(f"/devices/{device_id}")
    assert (resp.status_code, resp.json()) == (404, {"detail": _DEVICE})


@pytest.mark.asyncio
async def test_a_job_gone_before_the_cancel_swap_answers_404(world):
    """The cancel read a pending job, but the compare-and-swap found no row and the
    re-read found none either (the job was removed in between): 404, the same body
    as an unknown job, never a 409 naming a status of None."""
    job_id = uuid.uuid4()
    ghost = DeviceConfigApplyJob(
        id=job_id,
        device_id=uuid.uuid4(),
        version_id=uuid.uuid4(),
        scheduled_for=datetime(2030, 1, 1, tzinfo=timezone.utc),
        status="pending",
        created_by=uuid.UUID(ADMIN["sub"]),
    )

    async def session_that_read_the_job_before_it_went():
        async with TestSessionLocal() as session:
            real_get = session.get

            async def get(model, ident, **kw):
                if model is DeviceConfigApplyJob and ident == job_id:
                    return ghost
                return await real_get(model, ident, **kw)

            session.get = get
            yield session

    app.dependency_overrides[get_db] = session_that_read_the_job_before_it_went
    resp = await world.client.delete(f"/apply-jobs/{job_id}")
    assert (resp.status_code, resp.json()) == (404, {"detail": _JOB})


# --- cancel and restore refusals -----------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_of_another_users_job_answers_403_with_its_detail(world):
    job_id = await world.get("job")
    _as(USER)
    resp = await world.client.delete(f"/apply-jobs/{job_id}")
    assert (resp.status_code, resp.json()) == (
        403,
        {"detail": "Not authorized to cancel this job"},
    )


@pytest.mark.asyncio
async def test_cancel_of_a_job_that_is_not_pending_answers_409_naming_its_status(world):
    job_id = await world.get("job")
    assert (await world.client.delete(f"/apply-jobs/{job_id}")).status_code == 204
    resp = await world.client.delete(f"/apply-jobs/{job_id}")
    assert (resp.status_code, resp.json()) == (
        409,
        {"detail": "Job is 'cancelled', not cancellable"},
    )


@pytest.mark.asyncio
async def test_restore_without_manage_answers_403_with_its_detail(world):
    path = await world.fill("/devices/{device}/config-versions/{version}/restore")
    _as(USER)
    with patch(
        "app.routers.device_configs._user_can_manage_device", new=AsyncMock(return_value=False)
    ):
        resp = await world.client.post(path, json={}, headers=BEARER)
    assert (resp.status_code, resp.json()) == (
        403,
        {"detail": "manage permission required on this device (or active reservation ownership)"},
    )


class _Answer:
    def __init__(self, status_code: int, body) -> None:
        self.status_code = status_code
        self._body = body

    def json(self, **_kwargs):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _ReservationsClient:
    """Stands in for the guard module's httpx.AsyncClient only: records each GET and
    gives the case's answer (or raises it)."""

    def __init__(self, answer, asked: list) -> None:
        self._answer = answer
        self._asked = asked

    def __call__(self, **_kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def get(self, url, headers=None):
        self._asked.append((url, headers))
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer


_GUARD_UPSTREAM_CASES = [
    (
        "unreachable",
        httpx.ConnectError("refused"),
        "reservations service unreachable while checking active reservations",
    ),
    (
        "non-200",
        _Answer(500, []),
        "reservations service returned an error while checking active reservations",
    ),
    (
        "unparseable",
        _Answer(200, ValueError("Expecting value")),
        "reservations service returned an unparseable body while checking active reservations",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer, detail",
    [case[1:] for case in _GUARD_UPSTREAM_CASES],
    ids=[case[0] for case in _GUARD_UPSTREAM_CASES],
)
async def test_restore_answers_503_naming_how_reservations_failed(world, answer, detail):
    """CFG-VER-13, through the route: the real guard, with only its HTTP client
    replaced, and only inside the guard's module (the global httpx is untouched)."""
    from types import SimpleNamespace

    from app.services import reservation_guard

    device_id = await world.get("device")
    path = await world.fill("/devices/{device}/config-versions/{version}/restore")
    asked: list = []
    fake_httpx = SimpleNamespace(
        AsyncClient=_ReservationsClient(answer, asked), HTTPError=httpx.HTTPError
    )
    with (
        patch(
            "app.routers.device_configs.find_blocking_reservations_for_device",
            new=reservation_guard.find_blocking_reservations_for_device,
        ),
        patch.object(reservation_guard, "httpx", fake_httpx),
    ):
        resp = await world.client.post(path, json={})
    assert (resp.status_code, resp.json()) == (503, {"detail": detail})
    assert asked == [
        (
            f"http://reservations:8000/internal/by-device/{device_id}",
            {"X-Internal-Token": "test-token"},
        )
    ]


# --- upload, template, and visibility-lookup texts -----------------------------------

_FILE_NAME_REFUSED = "Invalid file name: path separators and traversal segments are not allowed"


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ["a..b.zip", "~home.zip"])
async def test_a_driver_upload_with_a_traversal_file_name_answers_its_fixed_422(world, filename):
    resp = await world.client.post(
        "/drivers",
        data={"name": "Drv Bad", "connection_type": "Management"},
        files={"file": (filename, io.BytesIO(b"PK\x03\x04"), "application/zip")},
    )
    assert (resp.status_code, resp.json()) == (422, {"detail": _FILE_NAME_REFUSED})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "keys, named",
    [
        (["a", "b", "a", "c"], "a"),
        (["a", "b", "a", "b", "c"], "a, b"),
    ],
    ids=["one-duplicate", "two-duplicates"],
)
async def test_duplicate_field_keys_are_refused_naming_only_the_repeats(world, keys, named):
    """INV-TPL-5: the message lists each repeated key, and no key that appears once."""
    fields = [{"key": k, "label": k.upper(), "type": "string"} for k in keys]
    resp = await world.client.post(
        "/templates",
        json={
            "name": "Dupes",
            "template_type": "port",
            "sections": [{"name": "S", "fields": fields}],
        },
    )
    assert resp.status_code == 422, resp.text
    [item] = resp.json()["detail"]
    assert (item["loc"], item["msg"]) == (
        ["body", "sections", 0],
        f"Value error, Duplicate field keys in section: {named}",
    )


@pytest.mark.asyncio
async def test_a_visibility_lookup_without_an_authorization_header_answers_500(world):
    """INV-VIS-3: no header to forward is a contract breach, answered 500 with its
    text, never an empty visibility."""
    await world.get("device")
    _as(USER)
    resp = await world.client.get("/devices")
    assert (resp.status_code, resp.json()) == (
        500,
        {"detail": "internal: missing Authorization header while resolving user groups"},
    )


@pytest.mark.asyncio
async def test_a_group_name_lookup_without_an_authorization_header_answers_500(world):
    """INV-VIS-3: the device's group is granted to a user group, so there is a name
    to look up and no header to forward it with."""
    group_id = await world.get("group")
    device_id = await world.get("device")
    added = await world.client.post(
        f"/device-groups/{group_id}/devices/bulk", json={"device_ids": [device_id]}
    )
    assert added.status_code == 200, added.text
    granted = await world.client.post(
        f"/device-groups/{group_id}/permissions/bulk", json={"user_group_ids": [str(uuid.uuid4())]}
    )
    assert granted.status_code == 200, granted.text
    resp = await world.client.get(f"/device-groups/device/{device_id}")
    assert (resp.status_code, resp.json()) == (
        500,
        {"detail": "internal: missing Authorization header while resolving group names"},
    )


@pytest.mark.asyncio
async def test_a_group_name_lookup_with_no_user_group_to_name_needs_no_header(world):
    """INV-VIS-3's limit: with no user group granted there is nothing to look up, so
    the read answers without asking auth and without the 500."""
    group_id = await world.get("group")
    device_id = await world.get("device")
    added = await world.client.post(
        f"/device-groups/{group_id}/devices/bulk", json={"device_ids": [device_id]}
    )
    assert added.status_code == 200, added.text
    resp = await world.client.get(f"/device-groups/device/{device_id}")
    assert resp.status_code == 200, resp.text
    [group] = resp.json()
    assert (group["id"], group["user_groups"]) == (group_id, [])
