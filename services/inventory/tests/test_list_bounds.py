"""Every paginated inventory list holds the same bounds, defaults, and order.

The seven offset-paginated lists (`GET /devices`, `/templates`, `/hypervisors`,
`/drivers`, `/device-groups`, `/devices/{id}/config-versions`, and
`/devices/{id}/apply-jobs`) take `skip` (at least 0, default 0) and `limit` (1 to
500, default 50), pass both to the query, and answer `{items, total, skip, limit}`
with `total` counting every matching row (0 for none). INV-LIST-4 states the bounds
for `GET /devices`; the section 5 prose of `docs/specs/inventory.md` and of
`docs/specs/device-configuration.md` gives the other lists the same bounds.

Each list keeps its stated order: `created_at` newest first for devices, templates,
and hypervisors (INV-LIST-17, INV-TPL-27, INV-HYP-13), version number highest first
for config versions (CFG-VER-6), `scheduled_for` latest first for apply jobs
(CFG-JOB-8), and name for drivers and device groups (the section 5 prose of
`docs/specs/inventory.md`, under no rule id). Every seeded sort key is distinct, so
these tests do not reach the id tie-break; `test_list_order_tiebreak.py` pins that.

Each list is seeded with 51 rows, one more than the default page, and with 501 rows,
one more than the largest page, for the edge test. Rows are inserted in an order that
is neither the list's order nor its reverse, with ids in neither order either and, for
the five lists not under a device, a second key (the name or `created_at`) in neither
order, so an `ORDER BY` that is dropped, or that sorts on the id or that second key,
cannot pass on SQLite's scan order. The two per-device lists also seed another
device's rows, which must neither appear nor count. The reads with an order of their
own and no paging (a device's ports by `created_at`, a device's groups by name, and
both exports by name, in CSV and JSON) are pinned at the end the same way.

SQLite reads a negative OFFSET as 0, so a `skip` default of -1 is caught by the
echoed `skip` in the answer and by the parameter defaults in the OpenAPI document,
not by the rows.
"""

import csv
import io
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device, DeviceStatus, TopologyType
from app.models.device_config_apply_job import DeviceConfigApplyJob
from app.models.device_config_version import DeviceConfigVersion
from app.models.device_group import DeviceGroup, DeviceGroupDevice
from app.models.driver_package import DriverPackage
from app.models.hypervisor import Hypervisor
from app.models.port import Port
from app.models.template import DeviceTemplate
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

BASE = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)
ROWS = 51  # one more than the default page of 50
FULL_ROWS = 501  # one more than the largest page of 500


def _insert_order(count: int) -> list[int]:
    """The ranks (0 is first in the list's order) in insertion order.

    A stride coprime with the count visits every rank once; for the 7, 51, and 501
    rows the order tests seed, that order is neither ascending nor descending.
    """
    stride = 19 if count % 19 else 7
    return [(position * stride) % count for position in range(count)]


def _scatter(rank: int, count: int) -> int:
    """A second key for the same rank; for 7, 51, and 501 rows, in neither the
    rank's order nor its reverse."""
    stride = 3 if count % 3 else 13
    return (rank * stride) % max(count, 1)


def _id(kind: int, rank: int, count: int) -> uuid.UUID:
    """An id from a second coprime stride; for 7, 51, and 501 rows its order is
    neither the rank order nor its reverse."""
    return uuid.UUID(int=(0xB0D5 << 96) | (kind << 64) | ((rank * 23) % count + 1))


async def override_get_db():
    async with TestSessionLocal() as session:
        yield session


def override_admin():
    return {"sub": "00000000-0000-0000-0000-000000000001", "username": "admin", "role": "admin"}


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = override_admin
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def _driver_row(name: str, ident: uuid.UUID | None = None) -> DriverPackage:
    return DriverPackage(
        id=ident or uuid.uuid4(),
        name=name,
        connection_type="Management",
        filename=f"{name}.zip",
        storage_key=f"drivers/{name}.zip",
        size_bytes=10,
        sha256=name,
        uploaded_by="admin",
    )


async def _driver(session, name: str = "bounds-driver") -> DriverPackage:
    driver = _driver_row(name)
    session.add(driver)
    await session.flush()
    return driver


async def _template(session, name: str = "bounds-template", **extra) -> DeviceTemplate:
    if "driver_id" not in extra:
        extra["driver_id"] = (await _driver(session, f"{name}-driver")).id
    template = DeviceTemplate(name=name, sections=[], **extra)
    session.add(template)
    await session.flush()
    return template


def _device(template, name: str, **extra) -> Device:
    return Device(
        name=name,
        template_id=template.id,
        topology_type=TopologyType.PHYSICAL,
        status=DeviceStatus.AVAILABLE,
        field_data={},
        **extra,
    )


async def _device_with_version(session, template, name: str, versions: int):
    """A device and its versions numbered 1 to `versions`; answers (device, versions)."""
    device = _device(template, name)
    session.add(device)
    await session.flush()
    rows = []
    for number in range(1, versions + 1):
        version = DeviceConfigVersion(
            device_id=device.id,
            version_number=number,
            connection_type="Management",
            config={"vlan": number},
            created_by=uuid.uuid4(),
        )
        session.add(version)
        rows.append(version)
    await session.flush()
    return device, rows


# Each seeder writes `count` rows of one list and answers the list's path and the
# ids in the list's documented order. `count` may be 0.


async def _seed_devices(session, count: int):
    template = await _template(session)
    expected = {}
    for rank in _insert_order(count):
        ident = _id(1, rank, count)
        session.add(
            _device(
                template,
                f"dev-{_scatter(rank, count):03d}-{rank:03d}",
                id=ident,
                created_at=BASE - timedelta(minutes=rank),
            )
        )
        expected[rank] = ident
    return "/devices", [str(expected[r]) for r in range(count)]


async def _seed_templates(session, count: int):
    driver = await _driver(session)
    expected = {}
    for rank in _insert_order(count):
        ident = _id(2, rank, count)
        session.add(
            DeviceTemplate(
                id=ident,
                name=f"tpl-{_scatter(rank, count):03d}-{rank:03d}",
                driver_id=driver.id,
                sections=[],
                created_at=BASE - timedelta(minutes=rank),
            )
        )
        expected[rank] = ident
    return "/templates", [str(expected[r]) for r in range(count)]


async def _seed_hypervisors(session, count: int):
    expected = {}
    for rank in _insert_order(count):
        ident = _id(3, rank, count)
        session.add(
            Hypervisor(
                id=ident,
                name=f"hv-{_scatter(rank, count):03d}-{rank:03d}",
                endpoint="https://pve.example:8006",
                hypervisor_type="proxmox",
                secret_id=uuid.uuid4(),
                created_at=BASE - timedelta(minutes=rank),
            )
        )
        expected[rank] = ident
    return "/hypervisors", [str(expected[r]) for r in range(count)]


async def _seed_drivers(session, count: int):
    # Name order is the rank; created_at is scattered, so neither a created_at
    # order nor the insertion order passes for it.
    expected = {}
    for rank in _insert_order(count):
        ident = _id(4, rank, count)
        driver = _driver_row(f"drv-{rank:03d}", ident)
        driver.created_at = BASE + timedelta(minutes=_scatter(rank, count))
        session.add(driver)
        expected[rank] = ident
    return "/drivers", [str(expected[r]) for r in range(count)]


async def _seed_device_groups(session, count: int):
    expected = {}
    for rank in _insert_order(count):
        ident = _id(5, rank, count)
        session.add(
            DeviceGroup(
                id=ident,
                name=f"grp-{rank:03d}",
                created_at=BASE + timedelta(minutes=_scatter(rank, count)),
            )
        )
        expected[rank] = ident
    return "/device-groups", [str(expected[r]) for r in range(count)]


async def _seed_config_versions(session, count: int):
    template = await _template(session)
    device = _device(template, "versions-device")
    session.add(device)
    await session.flush()
    expected = {}
    for rank in _insert_order(count):
        ident = _id(6, rank, count)
        session.add(
            DeviceConfigVersion(
                id=ident,
                device_id=device.id,
                version_number=count - rank,  # rank 0 is the highest number
                connection_type="Management",
                config={"rank": rank},
                created_by=uuid.uuid4(),
            )
        )
        expected[rank] = ident
    # Another device's versions neither appear nor count.
    await _device_with_version(session, template, "versions-other", 3)
    return f"/devices/{device.id}/config-versions", [str(expected[r]) for r in range(count)]


async def _seed_apply_jobs(session, count: int):
    template = await _template(session)
    device, (version,) = await _device_with_version(session, template, "jobs-device", 1)
    other, (other_version,) = await _device_with_version(session, template, "jobs-other", 1)
    expected = {}
    for rank in _insert_order(count):
        ident = _id(7, rank, count)
        session.add(
            DeviceConfigApplyJob(
                id=ident,
                device_id=device.id,
                version_id=version.id,
                scheduled_for=BASE - timedelta(minutes=rank),
                created_by=uuid.uuid4(),
            )
        )
        expected[rank] = ident
    # Another device's jobs, one newer than any of this device's, neither appear
    # nor count.
    for minutes in (5, -3, -90):
        session.add(
            DeviceConfigApplyJob(
                device_id=other.id,
                version_id=other_version.id,
                scheduled_for=BASE + timedelta(minutes=minutes),
                created_by=uuid.uuid4(),
            )
        )
    await session.flush()
    return f"/devices/{device.id}/apply-jobs", [str(expected[r]) for r in range(count)]


SEEDERS = {
    "devices": _seed_devices,
    "templates": _seed_templates,
    "hypervisors": _seed_hypervisors,
    "drivers": _seed_drivers,
    "device-groups": _seed_device_groups,
    "config-versions": _seed_config_versions,
    "apply-jobs": _seed_apply_jobs,
}
LISTS = list(SEEDERS)

# The OpenAPI path of each list, written out.
OPENAPI_PATHS = {
    "devices": "/devices",
    "templates": "/templates",
    "hypervisors": "/hypervisors",
    "drivers": "/drivers",
    "device-groups": "/device-groups",
    "config-versions": "/devices/{device_id}/config-versions",
    "apply-jobs": "/devices/{device_id}/apply-jobs",
}


async def _seed(kind: str, count: int):
    async with TestSessionLocal() as session:
        path, expected = await SEEDERS[kind](session, count)
        await session.commit()
    return path, expected


async def _page(client, path: str, **params) -> dict:
    resp = await client.get(path, params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _ids(body: dict) -> list[str]:
    return [row["id"] for row in body["items"]]


# ---- defaults -------------------------------------------------------------------


@pytest.mark.parametrize("kind", LISTS)
async def test_a_call_without_skip_or_limit_answers_the_first_fifty_rows(client, kind):
    path, expected = await _seed(kind, ROWS)
    body = await _page(client, path)
    assert (body["skip"], body["limit"], body["total"]) == (0, 50, ROWS)
    assert _ids(body) == expected[:50]


@pytest.mark.parametrize("kind", LISTS)
async def test_a_skip_without_a_limit_pages_fifty_and_a_limit_without_a_skip_starts_at_zero(
    client, kind
):
    path, expected = await _seed(kind, ROWS)
    body = await _page(client, path, skip=1)
    assert (body["skip"], body["limit"], body["total"]) == (1, 50, ROWS)
    assert _ids(body) == expected[1:51]
    body = await _page(client, path, limit=2)
    assert (body["skip"], body["limit"], body["total"]) == (0, 2, ROWS)
    assert _ids(body) == expected[:2]


@pytest.mark.parametrize("kind", LISTS)
def test_the_published_parameters_carry_the_bounds_and_defaults(kind):
    app.openapi_schema = None  # rebuild from the routes, not a cached copy
    operation = app.openapi()["paths"][OPENAPI_PATHS[kind]]["get"]
    params = {p["name"]: p for p in operation["parameters"] if p["in"] == "query"}
    published = {
        name: {key: params[name]["schema"].get(key) for key in ("minimum", "maximum", "default")}
        for name in ("skip", "limit")
    }
    assert published == {
        "skip": {"minimum": 0, "maximum": None, "default": 0},
        "limit": {"minimum": 1, "maximum": 500, "default": 50},
    }
    assert params["skip"]["required"] is False
    assert params["limit"]["required"] is False


# ---- bounds ---------------------------------------------------------------------

# (parameter, refused value, pydantic error type, message): one table for every list.
REFUSED = [
    ("skip", -1, "greater_than_equal", "Input should be greater than or equal to 0"),
    ("limit", 0, "greater_than_equal", "Input should be greater than or equal to 1"),
    ("limit", 501, "less_than_equal", "Input should be less than or equal to 500"),
]


@pytest.mark.parametrize("kind", LISTS)
@pytest.mark.parametrize(("param", "value", "error_type", "msg"), REFUSED)
async def test_a_page_parameter_out_of_range_is_refused(
    client, kind, param, value, error_type, msg
):
    path, _ = await _seed(kind, 2)
    resp = await client.get(path, params={param: value})
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": [{"type": error_type, "loc": ["query", param], "msg": msg}]}


@pytest.mark.parametrize("kind", LISTS)
async def test_the_edges_of_the_range_are_accepted_and_reach_the_query(client, kind):
    """501 rows, one more than the largest page, so `limit=500` must answer 500 rows
    and `skip=500` the last one: a cap below 500 anywhere on the way fails."""
    path, expected = await _seed(kind, FULL_ROWS)

    body = await _page(client, path, skip=0, limit=1)
    assert (body["skip"], body["limit"], body["total"]) == (0, 1, FULL_ROWS)
    assert _ids(body) == expected[:1]

    body = await _page(client, path, skip=0, limit=500)
    assert (body["skip"], body["limit"], body["total"]) == (0, 500, FULL_ROWS)
    assert len(body["items"]) == 500
    assert _ids(body) == expected[:500]

    body = await _page(client, path, skip=500, limit=500)
    assert (body["skip"], body["limit"], body["total"]) == (500, 500, FULL_ROWS)
    assert _ids(body) == expected[500:]

    body = await _page(client, path, skip=FULL_ROWS, limit=500)
    assert (body["skip"], body["total"], body["items"]) == (FULL_ROWS, FULL_ROWS, [])


@pytest.mark.parametrize("kind", LISTS)
@pytest.mark.parametrize("limit", [7, 50])
async def test_a_skip_and_limit_walk_returns_every_row_once_in_order(client, kind, limit):
    path, expected = await _seed(kind, ROWS)
    seen: list[str] = []
    for skip in range(0, ROWS, limit):
        body = await _page(client, path, skip=skip, limit=limit)
        assert (body["skip"], body["limit"], body["total"]) == (skip, limit, ROWS)
        assert len(body["items"]) == min(limit, ROWS - skip)
        seen += _ids(body)
    assert seen == expected


@pytest.mark.parametrize("kind", LISTS)
async def test_an_empty_list_answers_a_total_of_zero(client, kind):
    path, expected = await _seed(kind, 0)
    assert expected == []
    body = await _page(client, path)
    # The config-version list also answers the device's current version (CFG-VER-17),
    # null for a device that has none.
    extra = {"current_config_version_id": None} if kind == "config-versions" else {}
    assert body == {"items": [], "total": 0, "skip": 0, "limit": 50, **extra}


# ---- the unpaginated reads with an order of their own -----------------------------

ORDER_ROWS = 7


async def test_a_devices_ports_are_listed_oldest_first(client):
    async with TestSessionLocal() as session:
        device_template = await _template(session)
        port_template = await _template(session, "bounds-port", template_type="port")
        device = _device(device_template, "ports-device")
        other = _device(device_template, "ports-other")
        session.add_all([device, other])
        await session.flush()
        expected = {}
        for rank in _insert_order(ORDER_ROWS):
            ident = _id(8, rank, ORDER_ROWS)
            session.add(
                Port(
                    id=ident,
                    # Name order is neither creation order nor its reverse.
                    name=f"port-{_scatter(rank, ORDER_ROWS):02d}",
                    device_id=device.id,
                    template_id=port_template.id,
                    field_data={},
                    created_at=BASE + timedelta(minutes=rank),
                )
            )
            await session.flush()
            expected[rank] = str(ident)
        session.add(
            Port(
                name="port-of-another-device",
                device_id=other.id,
                template_id=port_template.id,
                field_data={},
                created_at=BASE - timedelta(days=1),
            )
        )
        await session.commit()
    resp = await client.get(f"/devices/{device.id}/ports")
    assert resp.status_code == 200, resp.text
    assert [row["id"] for row in resp.json()] == [expected[r] for r in range(ORDER_ROWS)]


async def test_a_devices_groups_are_listed_by_name(client):
    async with TestSessionLocal() as session:
        template = await _template(session)
        device = _device(template, "grouped-device")
        session.add(device)
        await session.flush()
        expected = {}
        for rank in _insert_order(ORDER_ROWS):
            ident = _id(9, rank, ORDER_ROWS)
            session.add(
                DeviceGroup(
                    id=ident,
                    name=f"member-{rank:02d}",
                    created_at=BASE + timedelta(minutes=_scatter(rank, ORDER_ROWS)),
                )
            )
            session.add(DeviceGroupDevice(device_group_id=ident, device_id=device.id))
            await session.flush()
            expected[rank] = str(ident)
        # A group the device is not in never appears.
        session.add(DeviceGroup(name="member-00-not-a-member"))
        await session.commit()
    resp = await client.get(f"/device-groups/device/{device.id}")
    assert resp.status_code == 200, resp.text
    assert [row["id"] for row in resp.json()] == [expected[r] for r in range(ORDER_ROWS)]


async def _exported_names(client, path: str) -> list[str]:
    """The record names of the JSON export, after checking the CSV export agrees."""
    resp = await client.get(path, params={"format": "json"})
    assert resp.status_code == 200, resp.text
    names = [record["name"] for record in resp.json()["items"]]
    resp = await client.get(path, params={"format": "csv"})
    assert resp.status_code == 200, resp.text
    assert [row["name"] for row in csv.DictReader(io.StringIO(resp.text))] == names
    return names


async def test_the_device_export_is_in_name_order(client):
    async with TestSessionLocal() as session:
        template = await _template(session)
        for rank in _insert_order(ORDER_ROWS):
            session.add(
                _device(
                    template,
                    f"export-dev-{rank:02d}",
                    created_at=BASE + timedelta(minutes=_scatter(rank, ORDER_ROWS)),
                )
            )
            await session.flush()
        await session.commit()
    assert await _exported_names(client, "/devices/export") == [
        f"export-dev-{rank:02d}" for rank in range(ORDER_ROWS)
    ]


async def test_the_template_export_is_in_name_order(client):
    async with TestSessionLocal() as session:
        driver = await _driver(session)
        for rank in _insert_order(ORDER_ROWS):
            session.add(
                DeviceTemplate(
                    name=f"export-tpl-{rank:02d}",
                    driver_id=driver.id,
                    sections=[],
                    created_at=BASE + timedelta(minutes=_scatter(rank, ORDER_ROWS)),
                )
            )
            await session.flush()
        await session.commit()
    assert await _exported_names(client, "/templates/export") == [
        f"export-tpl-{rank:02d}" for rank in range(ORDER_ROWS)
    ]
