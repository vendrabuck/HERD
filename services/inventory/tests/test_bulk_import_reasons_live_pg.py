"""Postgres-live proof of inventory's request bounds and the bulk importers' row
reasons.

The unit suites run on SQLite, which enforces no column length, stores a NUL
character, and takes any integer; Postgres does none of these. Through the real
routes, with the request session on Postgres:

- a value at each bound of section 8.17 (INV-COL-1 to INV-COL-4, INV-POLL-5) is
  stored by its real column and read back unchanged, on the interactive create
  routes for templates, devices, ports, device groups, and hypervisors, so no
  bound is looser than its column;
- a value one past a bound, a NUL character, and a number that is not finite answer
  422 with exactly the one item naming the field on the interactive routes, and
  nothing is written;
- the same values in an import row reject that row with `<field>: <message>`
  (INV-BULK-9), a dry run and a commit report the same rows (INV-BULK-11,
  INV-BULK-18), and the rows before and after are judged on their own (INV-BULK-7);
- a row the database refuses outside the create and update functions gets the
  fixed reason for its SQLSTATE (INV-BULK-28): a BEFORE trigger this suite creates
  raises 40001, 40P01, 57014, 53300, and 08006, which read as the database being
  unavailable or busy, and 22001 and 22P02, which read by their class 22 entries,
  with the error's message, detail, and hint set from the row's own `field_data`;
  a class 23 refusal raised the same way on an update is answered by
  `update_device`'s own detail;
- a driver deleted, or a device name taken, by another connection between the
  import's lookup and the insert is answered by the create functions' own fixed
  details (INV-TPL-14, INV-DEV-1), which the importer keeps;
- a create-only import of devices or of templates (INV-BULK-31) never changes a row that
  took its row's name between the judgment of the name and the insert; of two requests for
  one name at the same moment (two create-only imports, one beside a plain create, one
  beside a rename into the name) exactly one gets it, the stored row holds that one's
  values, and the import's row is refused with the fixed reason; beside an update of the
  stored row itself, it is refused and the update alone is stored; and the judgment calls
  taken exactly the names the unique index refuses;
- of two creates of one template at the same moment by two admins, the stored row names the
  one whose create was answered 201, and no create, update, or import beside it changes
  that (INV-TPL-30);
- a generated dynamic-instance name is stored whole by the real column whatever the
  template name's length (INV-DYN-2);
- a `field_data` at the depth bound is stored by the real `json` column through the
  internal create and read back unchanged, one level past it is a 422 that writes
  nothing, and a row stored deeper is answered without its deep key, with
  `field_data_withheld` true and one warning per read (INV-COL-7, INV-DEV-19); a row
  stored 2000 levels deep is left out of the export, JSON and CSV, with one warning
  naming it, and a config version that deep makes the diff the fixed 409 (INV-BULK-29,
  CFG-VER-3); a port stored 2000 levels deep is answered on its detail and its
  device's port list without its deep key, with `field_data_withheld` true and one
  warning per read, beside a shallow port answered as stored (INV-PORT-12);
- a device create the database refuses answers `Device with name '<name>' already
  exists` only for a real unique violation, and `Device violates a database
  constraint` for any other class 23 refusal, a trigger's or a real foreign key's,
  on `POST /devices` and in an import row (INV-DEV-11).

Each test carries a marker value in the rows' other cells and asserts each outcome
and reason exactly, and that neither the response body nor any log record at INFO
and above carries the marker or any text from a database error.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). Used-ledger scoping (docs/specs/TESTING.md, issue #819):
every row this suite writes carries a random tag in its name; a foreign template and
device are seeded; every template, device, port, device group, and hypervisor it does
not own is snapshotted before and after each test and must be unchanged; its own and
its seeded rows are deleted in a finally each. The trigger is created and dropped by
its own test and refuses only rows whose name holds that test's tag.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import uuid
from contextvars import ContextVar
from unittest.mock import AsyncMock

import httpx
import pytest
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device
from app.models.device_config_version import DeviceConfigVersion
from app.models.device_group import DeviceGroup
from app.models.driver_package import DriverPackage
from app.models.hypervisor import Hypervisor
from app.models.port import Port
from app.models.template import DeviceTemplate
from app.schemas.column_bounds import INT32_MAX, NON_FINITE_NUMBER_MESSAGE
from app.services import bulk_service, hypervisor_service
from herd_common.column_text import NUL_TEXT_MESSAGE, NUL_TEXT_TYPE
from herd_common.json_depth import JSON_OBJECT_MAX_DEPTH, json_too_deep_refusal
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

# The unit-suite conftest sets DB_SCHEMA="", so the mapped tables carry no schema;
# the live database keeps them under "inventory".
_CONNECT_ARGS = {"server_settings": {"search_path": "inventory"}}
ADMIN = {"sub": "00000000-0000-0000-0000-00000000a002", "role": "admin", "username": "pg"}
RIVAL = {**ADMIN, "sub": "00000000-0000-0000-0000-00000000a003", "username": "rival"}
EDITOR = {**ADMIN, "sub": "00000000-0000-0000-0000-00000000a004", "username": "editor"}
# Who asks. A race sets it in the task that sends one of its requests.
CALLER: ContextVar[dict] = ContextVar("caller", default=ADMIN)

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

_REFUSED = "the database refused the row"
_BUSY = "the database was unavailable or busy; run the import again"
# A character outside the BMP: four bytes in UTF-8, one character to varchar(n).
_WIDE = "\U0001d11e"
_SECTIONS = [
    {
        "name": "G",
        "fields": [
            {"key": "pw", "label": "pw", "type": "password"},
            {"key": "code", "label": "code", "type": "string"},
            {"key": "n", "label": "n", "type": "number"},
        ],
    }
]


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def session_factory():
    engine = create_async_engine(PG_DSN, connect_args=_CONNECT_ARGS)
    await assert_connected_schema(engine, "inventory")
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def tag() -> str:
    return uuid.uuid4().hex[:10]


@pytest.fixture
def sentinel(tag) -> str:
    return f"pg-live-value-{tag}"


# (model, the columns compared) for every named table this suite writes.
_SNAPSHOT = (
    (Device, ("name", "field_data", "poll_interval_seconds", "updated_at")),
    (
        DeviceTemplate,
        ("name", "sections", "description", "part_number", "created_by", "updated_at"),
    ),
    (Port, ("name", "field_data", "updated_at")),
    (DeviceGroup, ("name", "description", "updated_at")),
    (Hypervisor, ("name", "endpoint", "hypervisor_type", "updated_at")),
)
# The config versions this suite writes carry no name: a foreign one is one whose
# device is not one of this test's, and deleting this test's devices deletes its own.
_VERSION_COLUMNS = (
    "device_id",
    "version_number",
    "connection_type",
    "config",
    "description",
    "restored_from_id",
    "last_apply_run_id",
)


async def _foreign_snapshot(session_factory, tag: str) -> dict:
    snapshot = {}
    async with session_factory() as s:
        for model, columns in _SNAPSHOT:
            rows = await s.execute(
                select(model.id, *(getattr(model, c) for c in columns)).where(
                    ~model.name.contains(tag)
                )
            )
            snapshot[model.__tablename__] = {row[0]: tuple(row[1:]) for row in rows}
        own_devices = select(Device.id).where(Device.name.contains(tag))
        rows = await s.execute(
            select(
                DeviceConfigVersion.id,
                *(getattr(DeviceConfigVersion, c) for c in _VERSION_COLUMNS),
            ).where(~DeviceConfigVersion.device_id.in_(own_devices))
        )
        snapshot[DeviceConfigVersion.__tablename__] = {row[0]: tuple(row[1:]) for row in rows}
    return snapshot


async def _delete_named(session_factory, name_part: str) -> None:
    async with session_factory() as s:
        for model in (Port, Device, DeviceTemplate, DriverPackage, DeviceGroup, Hypervisor):
            await s.execute(delete(model).where(model.name.contains(name_part)))
        await s.commit()


@pytest.fixture
async def lab(session_factory, tag, sentinel):
    """This test's own driver, template, and device, plus a foreign template, device,
    and config version; every row not of this test is snapshotted, and this test's are
    deleted."""
    foreign_tag = uuid.uuid4().hex[:10]
    async with session_factory() as s:
        driver = DriverPackage(
            name=f"pg-live-drv-{tag}",
            connection_type="Management",
            filename="d.zip",
            storage_key=f"k-{tag}",
            size_bytes=1,
            sha256="0" * 64,
            uploaded_by="pg",
        )
        s.add(driver)
        await s.flush()
        template = DeviceTemplate(
            name=f"pg-live-tpl-{tag}", vendor="V", model="M", sections=_SECTIONS
        )
        port_template = DeviceTemplate(
            name=f"pg-live-port-tpl-{tag}",
            template_type="port",
            vendor="V",
            model="M",
            sections=_SECTIONS,
        )
        foreign_template = DeviceTemplate(
            name=f"pg-live-foreign-{foreign_tag}", vendor="V", model="M", sections=_SECTIONS
        )
        s.add_all([template, port_template, foreign_template])
        await s.flush()
        device = Device(
            name=f"pg-live-dev-{tag}",
            template_id=template.id,
            topology_type="PHYSICAL",
            field_data={"pw": "own"},
        )
        foreign_device = Device(
            name=f"pg-live-foreign-{foreign_tag}",
            template_id=foreign_template.id,
            topology_type="PHYSICAL",
            field_data={"pw": "foreign"},
        )
        s.add_all([device, foreign_device])
        await s.flush()
        s.add(
            DeviceConfigVersion(
                device_id=foreign_device.id,
                version_number=1,
                connection_type="Management",
                config={"description": "foreign"},
                created_by=uuid.UUID(ADMIN["sub"]),
                author_name="pg",
            )
        )
        await s.commit()
    try:
        before = await _foreign_snapshot(session_factory, tag)
        assert before["devices"] and before["device_templates"]
        assert before["device_config_versions"]
        try:
            yield {
                "driver": driver.name,
                "driver_id": driver.id,
                "template": template.name,
                "template_id": template.id,
                "port_template_id": port_template.id,
                "device": device.name,
                "device_id": device.id,
            }
        finally:
            await _delete_named(session_factory, tag)
            assert await _foreign_snapshot(session_factory, tag) == before
    finally:
        await _delete_named(session_factory, foreign_tag)


@pytest.fixture
async def client(session_factory):
    async def pg_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = pg_db
    app.dependency_overrides[get_current_user_payload] = lambda: CALLER.get()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _by(caller: dict, request):
    """Await the request as that caller, in the task that awaits this."""
    CALLER.set(caller)
    return await request


async def _send(client, method: str, path: str, body: dict) -> httpx.Response:
    # Sent as text: json.dumps writes NaN and Infinity, which a client's encoder
    # may refuse.
    return await client.request(
        method, path, content=json.dumps(body), headers={"content-type": "application/json"}
    )


async def _import(
    client, resource: str, items: list, dry_run: bool, create_only: bool = False
) -> httpx.Response:
    resp = await client.post(
        f"/{resource}/import",
        params={
            "format": "json",
            "dry_run": str(dry_run).lower(),
            **({"create_only": "true"} if create_only else {}),
        },
        files={"file": ("f.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    return resp


def _assert_clean(text: str, sentinel: str) -> None:
    assert sentinel not in text
    assert "INSERT" not in text
    assert "UPDATE" not in text
    assert "[parameters" not in text
    assert "[SQL" not in text
    assert "sqlalche.me" not in text


def _outcomes(resp: httpx.Response) -> list[tuple]:
    return [(r["identity"], r["action"], r["reason"]) for r in resp.json()["rows"]]


async def _names(session_factory, model, tag: str) -> set[str]:
    async with session_factory() as s:
        rows = await s.execute(select(model.name).where(model.name.contains(tag)))
        return set(rows.scalars())


def _too_long(field: str, bound: int) -> str:
    return f"{field}: String should have at most {bound} characters"


def _over_int32(field: str) -> str:
    return f"{field}: Input should be less than or equal to {INT32_MAX}"


_NUL_MSG = NUL_TEXT_MESSAGE
_NON_FINITE_MSG = f"Value error, {NON_FINITE_NUMBER_MESSAGE}"


def _at(length: int, tag: str) -> str:
    """A value of exactly `length` characters that holds the tag."""
    return tag + _WIDE * (length - len(tag))


# Bounds: a value at each bound is stored by its real column ----------------------


async def test_values_at_each_bound_are_stored_by_the_real_columns(
    client, session_factory, lab, tag, monkeypatch
):
    monkeypatch.setattr(hypervisor_service, "validate_secret_exists", AsyncMock())
    template_body = {
        "name": _at(255, tag),
        "template_type": "port",
        "vendor": _WIDE * 255,
        "model": _WIDE * 255,
        "part_number": _WIDE * 255,
        "description": _WIDE * 5000,
        "icon": "data:" + "A" * 5000,
        "sections": [
            {
                "name": "G",
                "fields": [{"key": "n", "label": "n", "type": "number", "default": 1e308}],
            }
        ],
        "poll_interval_seconds": INT32_MAX,
    }
    # No committed device carries a poll interval, so no health poll picks one up;
    # the device column's largest value is proven by a dry-run import below, which
    # runs the same INSERT and UPDATE and rolls them back.
    device_body = {
        "name": _at(255, tag),
        "template_id": str(lab["template_id"]),
        "topology_type": "PHYSICAL",
        # A json column stores a NUL in a string, so field_data keeps one.
        "field_data": {"pw": "a\x00b", "n": 1e308},
    }
    group_body = {"name": _at(100, tag), "description": _WIDE * 2000}
    hypervisor_body = {
        "name": _at(255, tag),
        "endpoint": _WIDE * 512,
        "hypervisor_type": _WIDE * 50,
        "secret_id": str(uuid.uuid4()),
    }
    created = {}
    for key, path, body in (
        ("template", "/templates", template_body),
        ("device", "/devices", device_body),
        ("group", "/device-groups", group_body),
        ("hypervisor", "/hypervisors", hypervisor_body),
    ):
        resp = await _send(client, "POST", path, body)
        assert resp.status_code == 201, resp.text
        created[key] = resp.json()
    device_id = created["device"]["id"]
    port_body = {"name": _at(255, tag), "template_id": str(lab["port_template_id"])}
    resp = await _send(client, "POST", f"/devices/{device_id}/ports", port_body)
    assert resp.status_code == 201, resp.text
    bulk_body = {
        "name_prefix": _at(200, f"b{tag}"),
        "starting_index": 0,
        "instances": 1,
        "template_id": str(lab["port_template_id"]),
    }
    resp = await _send(client, "POST", f"/devices/{device_id}/ports/bulk", bulk_body)
    assert resp.status_code == 201, resp.text

    async with session_factory() as s:
        template = await s.get(DeviceTemplate, uuid.UUID(created["template"]["id"]))
        assert (template.name, template.vendor, template.model, template.part_number) == (
            template_body["name"],
            template_body["vendor"],
            template_body["model"],
            template_body["part_number"],
        )
        assert template.description == template_body["description"]
        assert template.sections[0]["fields"][0]["default"] == 1e308
        assert template.poll_interval_seconds == INT32_MAX
        device = await s.get(Device, uuid.UUID(device_id))
        assert (device.name, device.field_data) == (device_body["name"], device_body["field_data"])
        group = await s.get(DeviceGroup, uuid.UUID(created["group"]["id"]))
        assert (group.name, group.description) == (group_body["name"], group_body["description"])
        hypervisor = await s.get(Hypervisor, uuid.UUID(created["hypervisor"]["id"]))
        assert (hypervisor.name, hypervisor.endpoint, hypervisor.hypervisor_type) == (
            hypervisor_body["name"],
            hypervisor_body["endpoint"],
            hypervisor_body["hypervisor_type"],
        )
        ports = await s.execute(select(Port.name).where(Port.device_id == uuid.UUID(device_id)))
        assert set(ports.scalars()) == {port_body["name"], bulk_body["name_prefix"] + "0"}

    base = {"template_name": lab["template"], "topology_type": "PHYSICAL", "field_data": {}}
    items = [
        {**base, "name": f"poll-{tag}", "poll_interval_seconds": INT32_MAX},
        {**base, "name": lab["device"], "poll_interval_seconds": INT32_MAX},
    ]
    resp = await _import(client, "devices", items, dry_run=True)
    assert _outcomes(resp) == [
        (f"poll-{tag}", "create", None),
        (lab["device"], "update", None),
    ]
    async with session_factory() as s:
        own = await s.get(Device, lab["device_id"])
        assert own.poll_interval_seconds is None


async def test_values_past_a_bound_answer_422_on_the_interactive_routes(
    client, session_factory, lab, tag, sentinel, caplog
):
    caplog.set_level(logging.INFO)
    section = {"name": "G", "fields": [{"key": "pw", "label": "pw", "type": "password"}]}
    template = {"template_type": "port", "vendor": "V", "model": "M", "sections": [section]}
    device = {
        "template_id": str(lab["template_id"]),
        "topology_type": "PHYSICAL",
        "field_data": {"pw": sentinel},
    }
    nan_section = {
        "name": "G",
        "fields": [{"key": "n", "label": "n", "type": "number", "default": float("inf")}],
    }
    cases = [
        (
            "POST",
            "/devices",
            {**device, "name": f"poll-{tag}", "poll_interval_seconds": 2**40},
            "less_than_equal",
            ["poll_interval_seconds"],
            f"Input should be less than or equal to {INT32_MAX}",
        ),
        (
            "POST",
            "/devices",
            {**device, "name": f"nul\x00-{tag}"},
            NUL_TEXT_TYPE,
            ["name"],
            _NUL_MSG,
        ),
        (
            "POST",
            "/devices",
            {**device, "name": f"nan-{tag}", "field_data": {"pw": sentinel, "n": float("nan")}},
            "value_error",
            ["field_data"],
            _NON_FINITE_MSG,
        ),
        (
            "PUT",
            f"/devices/{lab['device_id']}",
            {"field_data": {"pw": sentinel}, "poll_interval_seconds": 2**31},
            "less_than_equal",
            ["poll_interval_seconds"],
            f"Input should be less than or equal to {INT32_MAX}",
        ),
        (
            "POST",
            "/templates",
            {**template, "name": "L" * 256 + tag, "description": sentinel},
            "string_too_long",
            ["name"],
            "String should have at most 255 characters",
        ),
        (
            "POST",
            "/templates",
            {**template, "name": f"desc-{tag}", "description": f"{sentinel}\x00"},
            NUL_TEXT_TYPE,
            ["description"],
            _NUL_MSG,
        ),
        (
            "POST",
            "/templates",
            {**template, "name": f"inf-{tag}", "description": sentinel, "sections": [nan_section]},
            "value_error",
            ["sections", 0, "fields", 0, "default"],
            _NON_FINITE_MSG,
        ),
        (
            "PUT",
            f"/templates/{lab['template_id']}",
            {"part_number": "P" * 300, "description": sentinel},
            "string_too_long",
            ["part_number"],
            "String should have at most 255 characters",
        ),
    ]
    for method, path, body, kind, loc, msg in cases:
        resp = await _send(client, method, path, body)
        assert resp.status_code == 422, resp.text
        assert resp.json() == {"detail": [{"type": kind, "loc": ["body", *loc], "msg": msg}]}
        _assert_clean(resp.text, sentinel)
    _assert_clean(caplog.text, sentinel)
    assert await _names(session_factory, Device, tag) == {lab["device"]}
    assert await _names(session_factory, DeviceTemplate, tag) == {
        lab["template"],
        f"pg-live-port-tpl-{tag}",
    }
    async with session_factory() as s:
        own = await s.get(Device, lab["device_id"])
        assert (own.field_data, own.poll_interval_seconds) == ({"pw": "own"}, None)
        own_template = await s.get(DeviceTemplate, lab["template_id"])
        assert (own_template.part_number, own_template.description) == (None, None)


# Import rows past a bound name the field ------------------------------------------


async def test_device_rows_past_a_column_bound_name_the_field(
    client, session_factory, lab, tag, sentinel, caplog
):
    caplog.set_level(logging.INFO)
    base = {"template_name": lab["template"], "topology_type": "PHYSICAL"}
    fd = {"pw": sentinel}
    items = [
        {**base, "name": f"before-{tag}", "field_data": fd},
        {**base, "name": f"int-{tag}", "field_data": fd, "poll_interval_seconds": 2**40},
        {**base, "name": f"nul\x00-{tag}", "field_data": fd},
        {**base, "name": f"nan-{tag}", "field_data": {"pw": sentinel, "n": float("nan")}},
        # An update of this test's own device.
        {**base, "name": lab["device"], "field_data": fd, "poll_interval_seconds": 2**31},
        {**base, "name": f"after-{tag}", "field_data": fd},
    ]
    expected = [
        (f"before-{tag}", "create", None),
        (f"int-{tag}", "reject", _over_int32("poll_interval_seconds")),
        (f"nul\x00-{tag}", "reject", f"name: {_NUL_MSG}"),
        (f"nan-{tag}", "reject", f"field_data: {_NON_FINITE_MSG}"),
        (lab["device"], "reject", _over_int32("poll_interval_seconds")),
        (f"after-{tag}", "create", None),
    ]
    rehearsal = await _import(client, "devices", items, dry_run=True)
    assert await _names(session_factory, Device, tag) == {lab["device"]}
    committed = await _import(client, "devices", items, dry_run=False)
    for resp in (rehearsal, committed):
        _assert_clean(resp.text, sentinel)
        assert _outcomes(resp) == expected
    _assert_clean(caplog.text, sentinel)
    assert "sqlstate=" not in caplog.text
    assert await _names(session_factory, Device, tag) == {
        lab["device"],
        f"before-{tag}",
        f"after-{tag}",
    }
    async with session_factory() as s:
        own = await s.get(Device, lab["device_id"])
        assert (own.field_data, own.poll_interval_seconds) == ({"pw": "own"}, None)


async def test_template_rows_past_a_column_bound_name_the_field(
    client, session_factory, lab, tag, sentinel, caplog
):
    caplog.set_level(logging.INFO)
    sections = [
        {
            "name": "G",
            "fields": [{"key": "pw", "label": "pw", "type": "password", "default": sentinel}],
        }
    ]
    inf_sections = [
        {
            "name": "G",
            "fields": [{"key": "n", "label": "n", "type": "number", "default": float("inf")}],
        }
    ]
    base = {"template_type": "port", "vendor": "V", "model": "M", "sections": sections}
    long_name = "L" * 256 + tag
    items = [
        {**base, "name": f"before-{tag}"},
        {**base, "name": long_name, "description": sentinel},
        {**base, "name": f"desc-{tag}", "description": f"{sentinel}\x00"},
        {**base, "name": f"vendor-{tag}", "vendor": "V" * 256, "description": sentinel},
        {**base, "name": f"inf-{tag}", "sections": inf_sections, "description": sentinel},
        # An update of this test's own template.
        {**base, "name": lab["template"], "template_type": "device", "part_number": "P" * 300},
        {**base, "name": f"after-{tag}"},
    ]
    expected = [
        (f"before-{tag}", "create", None),
        (long_name, "reject", _too_long("name", 255)),
        (f"desc-{tag}", "reject", f"description: {_NUL_MSG}"),
        (f"vendor-{tag}", "reject", _too_long("vendor", 255)),
        (f"inf-{tag}", "reject", f"sections.0.fields.0.default: {_NON_FINITE_MSG}"),
        (lab["template"], "reject", _too_long("part_number", 255)),
        (f"after-{tag}", "create", None),
    ]
    rehearsal = await _import(client, "templates", items, dry_run=True)
    assert await _names(session_factory, DeviceTemplate, tag) == {
        lab["template"],
        f"pg-live-port-tpl-{tag}",
    }
    committed = await _import(client, "templates", items, dry_run=False)
    for resp in (rehearsal, committed):
        _assert_clean(resp.text, sentinel)
        assert _outcomes(resp) == expected
    _assert_clean(caplog.text, sentinel)
    assert "sqlstate=" not in caplog.text
    assert await _names(session_factory, DeviceTemplate, tag) == {
        lab["template"],
        f"pg-live-port-tpl-{tag}",
        f"before-{tag}",
        f"after-{tag}",
    }
    async with session_factory() as s:
        own = await s.get(DeviceTemplate, lab["template_id"])
        assert own.part_number is None
        assert own.sections == _SECTIONS


# Refusals raised outside the create and update functions ---------------------------


@pytest.fixture
async def refusing_trigger(session_factory, lab, tag):
    """A BEFORE INSERT OR UPDATE trigger on devices that raises the SQLSTATE in a
    row's `field_data.code`, only for a row whose name holds this test's tag, with
    the error's message, detail, and hint all set from the row's `field_data`."""
    function = f"inventory.pg_live_refuse_{tag}"
    trigger = f"pg_live_refuse_{tag}"
    async with session_factory() as s:
        await s.execute(
            text(
                f"""
                CREATE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                  IF strpos(NEW.name, '{tag}') > 0 AND (NEW.field_data->>'code') IS NOT NULL
                  THEN
                    RAISE EXCEPTION USING
                      ERRCODE = NEW.field_data->>'code',
                      MESSAGE = NEW.field_data::text,
                      DETAIL = NEW.field_data::text,
                      HINT = NEW.field_data::text;
                  END IF;
                  RETURN NEW;
                END $$
                """
            )
        )
        await s.execute(
            text(
                f"CREATE TRIGGER {trigger} BEFORE INSERT OR UPDATE ON inventory.devices"
                f" FOR EACH ROW EXECUTE FUNCTION {function}()"
            )
        )
        await s.commit()
    try:
        yield
    finally:
        async with session_factory() as s:
            await s.execute(text(f"DROP TRIGGER IF EXISTS {trigger} ON inventory.devices"))
            await s.execute(text(f"DROP FUNCTION IF EXISTS {function}()"))
            await s.commit()


_TRIGGER_CASES = [
    ("40001", _BUSY),
    ("40P01", _BUSY),
    ("57014", _BUSY),
    ("53300", _BUSY),
    ("08006", _BUSY),
    ("22001", f"{_REFUSED}: a value is longer than its column allows"),
    ("22P02", f"{_REFUSED}: a value does not fit the type of its column"),
]


async def test_a_refusal_raised_outside_the_service_functions_gets_its_fixed_reason(
    client, session_factory, lab, tag, sentinel, refusing_trigger, caplog
):
    caplog.set_level(logging.INFO)
    base = {"template_name": lab["template"], "topology_type": "PHYSICAL"}
    items = [{**base, "name": f"before-{tag}", "field_data": {"pw": sentinel}}]
    items += [
        {**base, "name": f"code-{code}-{tag}", "field_data": {"pw": sentinel, "code": code}}
        for code, _ in _TRIGGER_CASES
    ]
    items += [
        # A class 23 refusal on an update: update_device answers it with its own detail.
        {**base, "name": lab["device"], "field_data": {"pw": sentinel, "code": "23514"}},
        {**base, "name": f"after-{tag}", "field_data": {"pw": sentinel}},
    ]
    expected = [(f"before-{tag}", "create", None)]
    expected += [(f"code-{code}-{tag}", "reject", reason) for code, reason in _TRIGGER_CASES]
    expected += [
        (lab["device"], "reject", "Device violates a database constraint"),
        (f"after-{tag}", "create", None),
    ]
    rehearsal = await _import(client, "devices", items, dry_run=True)
    assert await _names(session_factory, Device, tag) == {lab["device"]}
    committed = await _import(client, "devices", items, dry_run=False)
    for resp in (rehearsal, committed):
        _assert_clean(resp.text, sentinel)
        assert _outcomes(resp) == expected
    _assert_clean(caplog.text, sentinel)
    for code, _ in _TRIGGER_CASES:
        assert f"sqlstate={code}" in caplog.text
    assert await _names(session_factory, Device, tag) == {
        lab["device"],
        f"before-{tag}",
        f"after-{tag}",
    }
    async with session_factory() as s:
        own = await s.get(Device, lab["device_id"])
        assert own.field_data == {"pw": "own"}


async def test_a_template_whose_driver_goes_before_its_insert_gets_the_fixed_reason(
    client, session_factory, lab, tag, sentinel, caplog, monkeypatch
):
    """A foreign key violation (23503): another connection deletes the driver the
    row resolved by name, after the import's lookup and before the row's insert."""
    caplog.set_level(logging.INFO)
    real = bulk_service.create_template

    async def driver_goes_first(db, data, **kwargs):
        if data.driver_id == lab["driver_id"]:
            async with session_factory() as other:
                await other.execute(delete(DriverPackage).where(DriverPackage.id == data.driver_id))
                await other.commit()
        return await real(db, data, **kwargs)

    monkeypatch.setattr(bulk_service, "create_template", driver_goes_first)
    sections = [
        {
            "name": "G",
            "fields": [{"key": "pw", "label": "pw", "type": "password", "default": sentinel}],
        }
    ]
    base = {"vendor": "V", "model": "M", "description": sentinel, "sections": sections}
    items = [
        {**base, "name": f"fk-{tag}", "template_type": "device", "driver_name": lab["driver"]},
        {**base, "name": f"after-{tag}", "template_type": "port"},
    ]
    resp = await _import(client, "templates", items, dry_run=False)
    _assert_clean(resp.text, sentinel)
    _assert_clean(caplog.text, sentinel)
    assert _outcomes(resp) == [
        (f"fk-{tag}", "reject", "Referenced hypervisor or driver does not exist"),
        (f"after-{tag}", "create", None),
    ]
    assert await _names(session_factory, DeviceTemplate, tag) == {
        lab["template"],
        f"pg-live-port-tpl-{tag}",
        f"after-{tag}",
    }


async def test_a_device_name_taken_before_its_insert_gets_the_fixed_reason(
    client, session_factory, lab, tag, sentinel, caplog, monkeypatch
):
    """A unique violation (23505): another connection commits a device of the same
    name after the import's lookup by name and before the row's insert."""
    caplog.set_level(logging.INFO)
    real = bulk_service.create_device
    raced = f"raced-{tag}"

    async def name_taken_first(db, data, **kwargs):
        if data.name == raced:
            async with session_factory() as other:
                other.add(
                    Device(
                        name=raced,
                        template_id=data.template_id,
                        topology_type="PHYSICAL",
                        field_data={"pw": "first"},
                    )
                )
                await other.commit()
        return await real(db, data, **kwargs)

    monkeypatch.setattr(bulk_service, "create_device", name_taken_first)
    base = {"template_name": lab["template"], "topology_type": "PHYSICAL"}
    items = [
        {**base, "name": raced, "field_data": {"pw": sentinel}},
        {**base, "name": f"after-{tag}", "field_data": {"pw": "x"}},
    ]
    resp = await _import(client, "devices", items, dry_run=False)
    _assert_clean(resp.text, sentinel)
    _assert_clean(caplog.text, sentinel)
    assert _outcomes(resp) == [
        (raced, "reject", f"Device with name '{raced}' already exists"),
        (f"after-{tag}", "create", None),
    ]
    async with session_factory() as s:
        winner = (await s.execute(select(Device).where(Device.name == raced))).scalar_one()
        assert winner.field_data == {"pw": "first"}


# Create only: a name is taken once ------------------------------------------------


class _Named:
    """What the create-only tests need of one importer: its model, its create function in
    `bulk_service`, and a row of it whose `mark` shows in one column."""

    def __init__(self, resource: str, lab: dict):
        self.resource = resource
        self.devices = resource == "devices"
        self.model = Device if self.devices else DeviceTemplate
        self.creator = "create_device" if self.devices else "create_template"
        self.lab = lab

    def taken(self, name: str) -> str:
        return f"{'Device' if self.devices else 'Template'} with name '{name}' already exists"

    def item(self, name: str, mark: str) -> dict:
        """A row of an import file."""
        if self.devices:
            refs = {"template_name": self.lab["template"], "topology_type": "CLOUD"}
            return {"name": name, **refs, "field_data": {"pw": mark}}
        return {
            "name": name,
            "driver_name": self.lab["driver"],
            "vendor": "V",
            "model": "M",
            "description": mark,
            "sections": _SECTIONS,
        }

    def body(self, name: str, mark: str) -> dict:
        """The same row for the create route."""
        item = self.item(name, mark)
        if self.devices:
            return {**item, "template_id": str(self.lab["template_id"]), "template_name": None}
        return {**item, "driver_id": str(self.lab["driver_id"]), "driver_name": None}

    def marked(self, mark: str) -> dict:
        """An update that changes the mark alone."""
        return {"field_data": {"pw": mark}} if self.devices else {"description": mark}

    async def stored(self, session_factory, name: str) -> dict:
        """Every column of the one row of that name."""
        async with session_factory() as s:
            row = await s.execute(select(self.model.__table__).where(self.model.name == name))
            return dict(row.mappings().one())

    def mark_of(self, row: dict) -> str:
        return row["field_data"]["pw"] if self.devices else row["description"]


@pytest.fixture(params=["devices", "templates"])
def named(request, lab) -> _Named:
    return _Named(request.param, lab)


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
async def test_a_name_taken_after_a_create_only_judgment_leaves_its_row_as_it_was(
    client, session_factory, named, tag, monkeypatch, dry_run
):
    """Another request creates a row of the file's name after the import judged the name
    free and before it writes the row: the file's row is refused, never an update."""
    judge = bulk_service._create_only_refusal
    raced = f"raced-{tag}"

    async def taken_after(db, model, name, taken_detail):
        refusal = await judge(db, model, name, taken_detail)
        if name == raced and refusal is None:
            first = await client.post(f"/{named.resource}", json=named.body(raced, "first"))
            assert first.status_code == 201, first.text
        return refusal

    monkeypatch.setattr(bulk_service, "_create_only_refusal", taken_after)
    items = [named.item(raced, "second"), named.item(f"after-{tag}", "x")]
    resp = await _import(client, named.resource, items, dry_run=dry_run, create_only=True)
    assert _outcomes(resp) == [
        (raced, "reject", named.taken(raced)),
        (f"after-{tag}", "create", None),
    ]
    first = await named.stored(session_factory, raced)
    assert named.mark_of(first) == "first"
    assert first["modified_by"] is None and first["updated_at"] == first["created_at"]
    # The name is stored now: the same file again is refused by the judgment itself.
    again = await _import(client, named.resource, items[:1], dry_run=dry_run, create_only=True)
    assert _outcomes(again) == _outcomes(resp)[:1]
    assert await named.stored(session_factory, raced) == first


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
async def test_a_create_only_import_refuses_a_nul_before_it_asks_the_database(
    client, named, tag, dry_run
):
    """Postgres refuses to look such a name up, so it is judged first (INV-BULK-28)."""
    stored = named.lab["device" if named.devices else "template"]
    items = [named.item(f"{stored}\0", "x"), named.item(f"after-{tag}", "x")]
    resp = await _import(client, named.resource, items, dry_run=dry_run, create_only=True)
    assert _outcomes(resp) == [
        (f"{stored}\0", "reject", f"name: {NUL_TEXT_MESSAGE}"),
        (f"after-{tag}", "create", None),
    ]


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "commit"])
async def test_a_create_only_judgment_takes_the_names_the_unique_index_refuses(
    client, session_factory, named, tag, monkeypatch, dry_run
):
    """Names a looser or a stricter comparison would take for the stored one, and a name
    twice in the file: with the judgments of a name taken out, the insert alone gives the
    same report."""
    long = f"{tag}-".ljust(255, "L")
    stored = [f"T{tag}", f"{tag}caf\u00e9", long]
    for name in stored:
        made = await client.post(f"/{named.resource}", json=named.body(name, "stored"))
        assert made.status_code == 201, made.text
    before = [await named.stored(session_factory, name) for name in stored]
    others = [
        f"t{tag}",
        f" T{tag}",
        f"T{tag}\u00a0",
        f"\u200bT{tag}",
        f"{tag}cafe\u0301",
        long[:-1],
        f"T{tag}\n",
    ]
    names = [*stored, *others, others[0]]

    async def no_refusal(*_args):
        return None

    monkeypatch.setattr(bulk_service, "_name_refusal", no_refusal)
    items = [named.item(name, "file") for name in names]
    judged = await _import(client, named.resource, items, dry_run=True, create_only=True)
    monkeypatch.setattr(bulk_service, "_create_only_refusal", no_refusal)
    inserted = await _import(client, named.resource, items, dry_run=dry_run, create_only=True)
    assert (
        _outcomes(judged)
        == _outcomes(inserted)
        == [
            *((name, "reject", named.taken(name)) for name in stored),
            *((name, "create", None) for name in others),
            (others[0], "reject", named.taken(others[0])),
        ]
    )
    assert [await named.stored(session_factory, name) for name in stored] == before


# Rounds of each race below, few enough for the gate.
RACE_ROUNDS = 24
# Where in the import the rival starts, one round after the other. A rival that starts
# with the import is first, as the import reads its file on a worker thread; one that
# starts at the judgment is answered before the import goes on, so the import has judged
# free a name that is taken; one that starts at the commit is second.
RACE_STARTS = ("with the import", "at the judgment", "at the insert", "at the commit")


class _Race:
    """One round: the rival waits for the import to reach `start`."""

    def __init__(self, start: str):
        self.start = start
        self.reached = asyncio.Event()
        self.answered = asyncio.Event()
        if start == "with the import":
            self.reached.set()

    def reach(self, step: str) -> bool:
        """Whether this is the first time the round's own step is reached."""
        first = step == self.start and not self.reached.is_set()
        if first:
            self.reached.set()
        return first

    async def rival(self, send):
        await asyncio.wait_for(self.reached.wait(), 20)
        try:
            return await send()
        finally:
            self.answered.set()


@pytest.mark.parametrize("rival", ["create-only import", "create", "rename"])
async def test_of_two_requests_for_one_name_exactly_one_gets_it(
    client, session_factory, named, tag, monkeypatch, rival
):
    judge, create = bulk_service._create_only_refusal, getattr(bulk_service, named.creator)
    path = f"/{named.resource}"

    async def judged(*args):
        refusal = await judge(*args)
        if race.reach("at the judgment"):
            await asyncio.wait_for(race.answered.wait(), 20)
        return refusal

    async def created(db, data, **kwargs):
        event.listen(
            db.sync_session, "before_commit", lambda _: race.reach("at the commit"), once=True
        )
        race.reach("at the insert")
        return await create(db, data, **kwargs)

    monkeypatch.setattr(bulk_service, "_create_only_refusal", judged)
    monkeypatch.setattr(bulk_service, named.creator, created)

    async def send_rival() -> tuple[bool, str | None]:
        """Whether the rival got the name, and its refusal when it did not."""
        if rival == "create-only import":
            item = named.item(name, "rival")
            resp = await _import(client, named.resource, [item], dry_run=False, create_only=True)
            [(_, action, reason)] = _outcomes(resp)
            assert action in ("create", "reject")
            return action == "create", reason
        if rival == "create":
            resp = await client.post(path, json=named.body(name, "rival"))
        else:
            resp = await client.put(f"{path}/{renamed}", json={"name": name})
        assert resp.status_code in (200, 201, 409), resp.text
        won = resp.status_code != 409
        return won, None if won else resp.json()["detail"]

    for n in range(RACE_ROUNDS):
        name = f"race-{n}-{tag}"
        if rival == "rename":
            resp = await client.post(path, json=named.body(f"{name}-old", "rival"))
            assert resp.status_code == 201, resp.text
            renamed = resp.json()["id"]
        item = named.item(name, "import")
        race = _Race(RACE_STARTS[n % len(RACE_STARTS)])

        report, (rival_won, rival_reason) = await asyncio.gather(
            _import(client, named.resource, [item], dry_run=False, create_only=True),
            _by(RIVAL, race.rival(send_rival)),
        )

        if race.start == "at the judgment":
            assert rival_won
        if rival_won:
            assert _outcomes(report) == [(name, "reject", named.taken(name))]
        else:
            assert _outcomes(report) == [(name, "create", None)]
            assert rival_reason == named.taken(name)
        assert report.json()["updated"] == 0
        row = await named.stored(session_factory, name)
        assert named.mark_of(row) == ("rival" if rival_won else "import")
        # The row names whose create won; a rename into the name created no row.
        created_it = RIVAL if rival_won and rival != "rename" else ADMIN
        assert row["created_by"] == uuid.UUID(created_it["sub"])


async def test_beside_every_other_write_a_template_names_whose_create_won(
    client, session_factory, lab, tag
):
    """INV-TPL-30: two creates of one name at one moment, by two admins, and then the
    loser's create again beside an update and an updating import, each by another one."""
    named = _Named("templates", lab)
    callers = {caller["username"]: caller for caller in (ADMIN, RIVAL)}
    for n in range(RACE_ROUNDS):
        name = f"creator-{n}-{tag}"

        def create(caller):
            body = named.body(name, caller["username"])
            return _by(caller, client.post("/templates", json=body))

        answers = await asyncio.gather(*(create(caller) for caller in callers.values()))
        made = {who: a for who, a in zip(callers, answers, strict=True) if a.status_code == 201}
        assert sorted(a.status_code for a in answers) == [201, 409]
        [(who, answer)] = made.items()
        winner = callers.pop(who)
        [loser] = callers.values()
        # The next round starts with the other one, so neither is always first.
        callers = {loser["username"]: loser, who: winner}
        row = await named.stored(session_factory, name)
        assert answer.json()["created_by"] == str(row["created_by"]) == winner["sub"]
        assert named.mark_of(row) == who and row["modified_by"] is None

        path = f"/templates/{answer.json()['id']}"
        again, updated, imported = await asyncio.gather(
            create(loser),
            _by(EDITOR, client.put(path, json=named.marked("edited"))),
            _by(loser, _import(client, "templates", [named.item(name, "file")], dry_run=False)),
        )
        assert (again.status_code, updated.status_code) == (409, 200), updated.text
        assert _outcomes(imported) == [(name, "update", None)]
        row = await named.stored(session_factory, name)
        assert row["created_by"] == uuid.UUID(winner["sub"])
        assert row["modified_by"] in (uuid.UUID(EDITOR["sub"]), uuid.UUID(loser["sub"]))


async def test_beside_an_update_of_the_stored_row_only_the_update_is_stored(
    client, session_factory, named, tag
):
    """A create-only import and the update route, for one stored row at one moment."""
    made = await client.post(f"/{named.resource}", json=named.body(f"held-{tag}", "at first"))
    assert made.status_code == 201, made.text
    name, path = made.json()["name"], f"/{named.resource}/{made.json()['id']}"
    before = await named.stored(session_factory, name)
    column = "field_data" if named.devices else "description"
    for n in range(RACE_ROUNDS):
        requests = [
            _import(client, named.resource, [named.item(name, "file")], False, create_only=True),
            _by(EDITOR, client.put(path, json=named.marked(f"update {n}"))),
        ]
        report, updated = await asyncio.gather(*requests)
        assert updated.status_code == 200, updated.text
        assert _outcomes(report) == [(name, "reject", named.taken(name))]
        after = await named.stored(session_factory, name)
        assert named.mark_of(after) == f"update {n}"
        assert after["modified_by"] == uuid.UUID(EDITOR["sub"])
        moved = {c for c in after if after[c] != before[c]}
        assert moved <= {column, "updated_at", "modified_by", "modified_by_name"}


# A generated device name always fits its column -----------------------------------


@pytest.mark.parametrize("length", [244, 245, 255])
async def test_generated_device_names_are_stored_by_the_real_column(
    client, session_factory, lab, tag, sentinel, caplog, length
):
    """The internal create names a dynamic instance after its template (INV-DYN-2).
    With a template name of 245 to 255 characters (four-byte characters here) every
    generated name is stored whole by the real devices.name column, and two creates
    get distinct names."""
    caplog.set_level(logging.INFO)
    async with session_factory() as s:
        recipe = DriverPackage(
            name=f"pg-live-recipe-{tag}",
            connection_type="Hypervisor",
            filename="r.zip",
            storage_key=f"r-{tag}",
            size_bytes=1,
            sha256="0" * 64,
            uploaded_by="pg",
        )
        hypervisor = Hypervisor(
            name=f"pg-live-hv-{tag}",
            endpoint="https://hv.example:8006",
            hypervisor_type="proxmox",
            secret_id=uuid.uuid4(),
        )
        s.add_all([recipe, hypervisor])
        await s.flush()
        template = DeviceTemplate(
            name=_at(length, tag),
            template_type="dynamic",
            vendor="V",
            model="M",
            driver_id=recipe.id,
            hypervisor_id=hypervisor.id,
            sections=_SECTIONS,
        )
        s.add(template)
        await s.commit()
        template_id, template_name = template.id, template.name

    reservation_id = uuid.uuid4()
    body = {
        "template_id": str(template_id),
        "reservation_id": str(reservation_id),
        "field_data": {"pw": sentinel},
    }
    answers = [
        await client.post(
            "/devices/internal", headers={"X-Internal-Token": "test-token"}, json=body
        )
        for _ in range(2)
    ]

    expected = []
    for n in (1, 2):
        suffix = f"-{str(reservation_id)[:8]}-{n}"
        expected.append(template_name[: 255 - len(suffix)] + suffix)
    for resp, name in zip(answers, expected, strict=True):
        assert resp.status_code == 201, resp.text
        assert resp.json()["name"] == name
    _assert_clean(caplog.text, sentinel)
    async with session_factory() as s:
        rows = await s.execute(
            select(Device.name, func.char_length(Device.name)).where(
                Device.template_id == template_id
            )
        )
        stored = dict(rows.all())
    assert set(stored) == set(expected)
    assert all(chars <= 255 for chars in stored.values())
    if length == 244:
        assert expected[0] == f"{template_name}-{str(reservation_id)[:8]}-1"
    else:
        assert stored[expected[0]] == 255


# A device create's integrity refusals ------------------------------------------------

_CONSTRAINT = "Device violates a database constraint"


@pytest.mark.parametrize("code", ["23514", "23503", "23502", "23P01", "23000"])
async def test_a_device_create_refused_for_anything_but_its_name_is_not_a_name_clash(
    client, session_factory, lab, tag, sentinel, refusing_trigger, caplog, code
):
    """Every integrity error on create used to answer `Device with name ... already
    exists`. A class 23 refusal that is not a unique violation, raised here by the
    trigger with the row's field data in its message, detail, and hint, answers the
    generic detail on the route and in an import row, and its log line names the
    SQLSTATE only."""
    caplog.set_level(logging.INFO)
    name = f"create-{code}-{tag}"
    payload = {
        "name": name,
        "template_id": str(lab["template_id"]),
        "topology_type": "PHYSICAL",
        "field_data": {"pw": sentinel, "code": code},
    }
    resp = await client.post("/devices", json=payload)
    assert resp.status_code == 409
    assert resp.json() == {"detail": _CONSTRAINT}
    _assert_clean(resp.text, sentinel)

    item = {
        "name": f"import-{code}-{tag}",
        "template_name": lab["template"],
        "topology_type": "PHYSICAL",
        "field_data": {"pw": sentinel, "code": code},
    }
    imported = await _import(client, "devices", [item], dry_run=False)
    _assert_clean(imported.text, sentinel)
    assert _outcomes(imported) == [(f"import-{code}-{tag}", "reject", _CONSTRAINT)]

    _assert_clean(caplog.text, sentinel)
    assert f"sqlstate={code}" in caplog.text
    assert await _names(session_factory, Device, tag) == {lab["device"]}


async def test_a_device_create_whose_name_is_taken_is_a_name_clash(client, lab, sentinel):
    """A real unique violation on create keeps the name detail."""
    payload = {
        "name": lab["device"],
        "template_id": str(lab["template_id"]),
        "topology_type": "PHYSICAL",
        "field_data": {"pw": sentinel},
    }
    resp = await client.post("/devices", json=payload)
    assert resp.status_code == 409
    assert resp.json() == {"detail": f"Device with name '{lab['device']}' already exists"}


async def test_a_template_deleted_before_a_device_insert_is_not_a_name_clash(
    client, session_factory, lab, tag, sentinel, caplog, monkeypatch
):
    """A real foreign key violation (23503): another connection deletes the device's
    template after create_device read it and before it inserts the device."""
    caplog.set_level(logging.INFO)
    async with session_factory() as s:
        doomed = DeviceTemplate(
            name=f"pg-live-doomed-{tag}", vendor="V", model="M", sections=_SECTIONS
        )
        s.add(doomed)
        await s.commit()
        doomed_id = doomed.id
    real_flush = AsyncSession.flush
    raced = False

    async def template_goes_first(self, *args, **kwargs):
        # The request's insert of the new device: another connection deletes the
        # template first, after create_device has read and checked it.
        nonlocal raced
        pending = [obj for obj in self.new if isinstance(obj, Device)]
        if not raced and any(obj.name == f"fk-{tag}" for obj in pending):
            raced = True
            async with session_factory() as other:
                await other.execute(delete(DeviceTemplate).where(DeviceTemplate.id == doomed_id))
                await other.commit()
        return await real_flush(self, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "flush", template_goes_first)
    payload = {
        "name": f"fk-{tag}",
        "template_id": str(doomed_id),
        "topology_type": "PHYSICAL",
        "field_data": {"pw": sentinel},
    }
    resp = await client.post("/devices", json=payload)
    assert resp.status_code == 409
    assert resp.json() == {"detail": _CONSTRAINT}
    _assert_clean(resp.text, sentinel)
    _assert_clean(caplog.text, sentinel)
    assert raced
    assert "sqlstate=23503" in caplog.text
    assert await _names(session_factory, Device, tag) == {lab["device"]}


# A dynamic-instance create's integrity refusals -----------------------------------


async def _dynamic_template(session_factory, tag: str) -> uuid.UUID:
    async with session_factory() as s:
        recipe = DriverPackage(
            name=f"pg-live-recipe-{tag}",
            connection_type="Hypervisor",
            filename="r.zip",
            storage_key=f"r-{tag}",
            size_bytes=1,
            sha256="0" * 64,
            uploaded_by="pg",
        )
        hypervisor = Hypervisor(
            name=f"pg-live-hv-{tag}",
            endpoint="https://hv.example:8006",
            hypervisor_type="proxmox",
            secret_id=uuid.uuid4(),
        )
        s.add_all([recipe, hypervisor])
        await s.flush()
        template = DeviceTemplate(
            name=f"pg-live-dyn-{tag}",
            template_type="dynamic",
            vendor="V",
            model="M",
            driver_id=recipe.id,
            hypervisor_id=hypervisor.id,
            sections=_SECTIONS,
        )
        s.add(template)
        await s.commit()
        return template.id


@pytest.mark.parametrize("named", [False, True], ids=["generated-name", "explicit-name"])
@pytest.mark.parametrize("code", ["23514", "23503"])
async def test_a_dynamic_instance_refused_for_anything_but_a_unique_violation_answers_at_once(
    client, session_factory, lab, tag, sentinel, refusing_trigger, caplog, code, named
):
    """The internal create tries the next generated name only after a unique
    violation (INV-DYN-10). A trigger refusing every insert of this test's rows with
    another class 23 SQLSTATE answers the generic detail after one insert, where
    the name loop used to run to its 10000-try cap."""
    caplog.set_level(logging.INFO)
    template_id = await _dynamic_template(session_factory, tag)
    body = {
        "template_id": str(template_id),
        "reservation_id": str(uuid.uuid4()),
        "request_id": str(uuid.uuid4()),
        "field_data": {"pw": sentinel, "code": code},
    }
    if named:
        body["name"] = f"dyn-{code}-{tag}"
    resp = await client.post(
        "/devices/internal", headers={"X-Internal-Token": "test-token"}, json=body
    )
    assert resp.status_code == 409
    assert resp.json() == {"detail": _CONSTRAINT}
    _assert_clean(resp.text, sentinel)
    _assert_clean(caplog.text, sentinel)
    assert caplog.text.count(f"sqlstate={code}") == 1
    assert await _names(session_factory, Device, tag) == {lab["device"]}


async def test_a_dynamic_instance_whose_generated_name_is_taken_tries_the_next(
    client, session_factory, lab, tag
):
    """A real unique violation on the generated name, with a request_id no device
    holds, moves on to the next n."""
    template_id = await _dynamic_template(session_factory, tag)
    reservation_id = uuid.uuid4()
    body = {
        "template_id": str(template_id),
        "reservation_id": str(reservation_id),
        "field_data": {"pw": "x"},
    }
    headers = {"X-Internal-Token": "test-token"}
    first = await client.post(
        "/devices/internal", headers=headers, json={**body, "request_id": str(uuid.uuid4())}
    )
    second = await client.post(
        "/devices/internal", headers=headers, json={**body, "request_id": str(uuid.uuid4())}
    )
    assert (first.status_code, second.status_code) == (201, 201)
    prefix = f"pg-live-dyn-{tag}-{str(reservation_id)[:8]}"
    assert (first.json()["name"], second.json()["name"]) == (f"{prefix}-1", f"{prefix}-2")


# The depth bound on the real json column (INV-COL-7, INV-DEV-19) ---------------------


def _deep_field_data(levels: int, sentinel: str) -> dict:
    """A field_data `levels` levels deep, objects and arrays alternating, holding the
    sentinel at the bottom."""
    value: object = sentinel
    for level in range(levels - 1, 0, -1):
        value = {"k": value} if level % 2 else [value]
    return {"pw": "x", "deep": value}


async def test_a_field_data_at_the_depth_bound_is_stored_and_a_deeper_row_reads_withheld(
    client, session_factory, lab, tag, sentinel, caplog
):
    """The internal create, the one route that takes a key the template does not define
    (INV-DYN-3): one level past the bound is a 422 that writes nothing; a value at the
    bound is stored by the real json column and answered back unchanged. A row given a
    value 300 levels deep through the session, as one stored before the bound was, is
    answered without its deep key, every other key as stored, with field_data_withheld
    true and one warning naming it, on the single read and the list, never a 500; its
    stored value, and the other device's, are untouched."""
    caplog.set_level(logging.INFO)
    template_id = await _dynamic_template(session_factory, tag)
    headers = {"X-Internal-Token": "test-token"}
    body = {"template_id": str(template_id), "reservation_id": str(uuid.uuid4())}

    past = await client.post(
        "/devices/internal",
        headers=headers,
        json={**body, "field_data": _deep_field_data(JSON_OBJECT_MAX_DEPTH + 1, sentinel)},
    )
    assert (past.status_code, past.json()) == (422, json_too_deep_refusal("body", "field_data"))
    _assert_clean(past.text, sentinel)
    assert await _names(session_factory, Device, tag) == {lab["device"]}

    at_bound = _deep_field_data(JSON_OBJECT_MAX_DEPTH, sentinel)
    created = await client.post(
        "/devices/internal", headers=headers, json={**body, "field_data": at_bound}
    )
    assert created.status_code == 201, created.text
    device_id = created.json()["id"]
    assert created.json()["field_data"] == at_bound
    read = await client.get(f"/devices/{device_id}/internal", headers=headers)
    assert (read.status_code, read.json()["field_data"]) == (200, at_bound)
    async with session_factory() as s:
        assert (await s.get(Device, uuid.UUID(device_id))).field_data == at_bound

    deeper = _deep_field_data(300, sentinel)
    async with session_factory() as s:
        row = await s.get(Device, uuid.UUID(device_id))
        row.field_data = deeper
        await s.commit()
    caplog.clear()
    single = await client.get(f"/devices/{device_id}")
    answered = ({"pw": "x"}, True)
    assert single.status_code == 200, single.text
    assert (single.json()["field_data"], single.json()["field_data_withheld"]) == answered
    listed = await client.get("/devices", params={"search": tag, "limit": 500})
    assert listed.status_code == 200, listed.text
    by_id = {item["id"]: item for item in listed.json()["items"]}
    assert (by_id[device_id]["field_data"], by_id[device_id]["field_data_withheld"]) == answered
    own = by_id[str(lab["device_id"])]
    assert (own["field_data"], own["field_data_withheld"]) == ({"pw": "own"}, False)
    _assert_clean(single.text + listed.text, sentinel)
    warnings = [
        r for r in caplog.records if getattr(r, "action", None) == "device_field_data_withheld"
    ]
    assert [(r.levelno, r.device_id) for r in warnings] == [(logging.WARNING, device_id)] * 2
    _assert_clean(caplog.text, sentinel)
    for record in caplog.records:
        _assert_clean(repr(vars(record)), sentinel)
    # Neither row's stored value is changed by the reads.
    async with session_factory() as s:
        assert (await s.get(Device, lab["device_id"])).field_data == {"pw": "own"}
        assert (await s.get(Device, uuid.UUID(device_id))).field_data == deeper


async def test_a_port_stored_2000_levels_deep_reads_withheld_beside_a_shallow_one(
    client, session_factory, lab, tag, sentinel, caplog
):
    """Issue #1861 on the real json column: a port given a field_data 2000 levels deep
    in the database, as one stored before the bound was, is answered on its detail and
    on its device's port list without the deep key, with field_data_withheld true and
    one warning naming it, never a 500; the shallow port beside it answers as stored
    with the flag false; neither stored value is changed (INV-PORT-12)."""
    caplog.set_level(logging.INFO)
    deeper = _deep_field_data(2000, sentinel)
    async with session_factory() as s:
        deep_port = Port(
            name=f"pg-live-port-deep-{tag}",
            device_id=lab["device_id"],
            template_id=lab["port_template_id"],
            field_data=deeper,
        )
        other_port = Port(
            name=f"pg-live-port-other-{tag}",
            device_id=lab["device_id"],
            template_id=lab["port_template_id"],
            field_data={"pw": "port"},
        )
        s.add_all([deep_port, other_port])
        await s.commit()
    deep_id, other_id = str(deep_port.id), str(other_port.id)

    single = await client.get(f"/ports/{deep_id}")
    assert single.status_code == 200, single.text
    assert (single.json()["field_data"], single.json()["field_data_withheld"]) == (
        {"pw": "x"},
        True,
    )
    listed = await client.get(f"/devices/{lab['device_id']}/ports")
    assert listed.status_code == 200, listed.text
    by_id = {item["id"]: item for item in listed.json()}
    assert (by_id[deep_id]["field_data"], by_id[deep_id]["field_data_withheld"]) == (
        {"pw": "x"},
        True,
    )
    assert (by_id[other_id]["field_data"], by_id[other_id]["field_data_withheld"]) == (
        {"pw": "port"},
        False,
    )
    _assert_clean(single.text + listed.text, sentinel)
    warnings = [
        r for r in caplog.records if getattr(r, "action", None) == "port_field_data_withheld"
    ]
    assert [(r.levelno, r.port_id) for r in warnings] == [(logging.WARNING, deep_id)] * 2
    for record in caplog.records:
        _assert_clean(repr(vars(record)), sentinel)
    async with session_factory() as s:
        assert (await s.get(Port, uuid.UUID(deep_id))).field_data == deeper
        assert (await s.get(Port, uuid.UUID(other_id))).field_data == {"pw": "port"}


async def test_a_row_stored_2000_levels_deep_is_left_out_of_the_export_and_refused_by_the_diff(
    client, session_factory, lab, tag, sentinel, caplog
):
    """Issue #1857 on the real json column: a device given a field_data 2000 levels deep
    through the session, past the interpreter's recursion limit, is left out of the
    export, JSON and CSV, with one warning naming it, while this test's other device is
    exported as stored; a config version 2000 levels deep makes the diff the fixed 409.
    Never a 500, and neither stored value is changed."""
    caplog.set_level(logging.INFO)
    deeper = _deep_field_data(2000, sentinel)
    async with session_factory() as s:
        deep_device = Device(
            name=f"pg-live-deep-{tag}",
            template_id=lab["template_id"],
            topology_type="PHYSICAL",
            field_data={"pw": "x"},
        )
        s.add(deep_device)
        await s.flush()
        deep_device.field_data = deeper
        deep_version = DeviceConfigVersion(
            device_id=deep_device.id,
            version_number=1,
            connection_type="Management",
            config={"description": "d", "deep": deeper["deep"]},
            created_by=uuid.UUID(ADMIN["sub"]),
            author_name="pg",
        )
        shallow_version = DeviceConfigVersion(
            device_id=deep_device.id,
            version_number=2,
            connection_type="Management",
            config={"description": "s"},
            created_by=uuid.UUID(ADMIN["sub"]),
            author_name="pg",
        )
        s.add_all([deep_version, shallow_version])
        await s.commit()
    deep_id = str(deep_device.id)

    for fmt in ("json", "csv"):
        caplog.clear()
        resp = await client.get("/devices/export", params={"format": fmt})
        assert resp.status_code == 200, resp.text
        if fmt == "json":
            items = [(i["name"], i["field_data"]) for i in resp.json()["items"]]
        else:
            rows = csv.DictReader(io.StringIO(resp.text))
            items = [(r["name"], json.loads(r["field_data"])) for r in rows]
        assert [item for item in items if tag in item[0]] == [(lab["device"], {"pw": "own"})]
        # The database is shared with other suites' rows, so the count is at least ours.
        assert int(resp.headers["x-export-skipped"]) >= 1
        assert sentinel not in resp.text
        left_out = [
            (r.levelno, r.device_id)
            for r in caplog.records
            if getattr(r, "action", None) == "device_left_out_of_export" and r.device_id == deep_id
        ]
        assert left_out == [(logging.WARNING, deep_id)]
        for record in caplog.records:
            _assert_clean(repr(vars(record)), sentinel)

    caplog.clear()
    diff = await client.get(
        f"/devices/{deep_id}/config-versions/diff",
        params={"from": str(shallow_version.id), "to": str(deep_version.id)},
    )
    assert (diff.status_code, diff.json()) == (
        409,
        {
            "detail": "Stored configuration is nested deeper than 63 levels and cannot be "
            "read or restored; create a new version to replace it"
        },
    )
    assert [
        (r.levelno, r.version_id)
        for r in caplog.records
        if getattr(r, "action", None) == "config_version_too_deep"
    ] == [(logging.WARNING, str(deep_version.id))]
    async with session_factory() as s:
        assert (await s.get(Device, deep_device.id)).field_data == deeper
        stored = await s.get(DeviceConfigVersion, deep_version.id)
        assert stored.config == {"description": "d", "deep": deeper["deep"]}


# The shared engine options on a real Postgres ---------------------------------------


async def test_a_postgres_error_from_the_shared_engine_names_no_bound_parameter(tag, caplog):
    """herd_common.database builds every service's engine with hide_parameters, so a
    refused statement's text, and a log line that prints it, names the statement and
    not its bound values. The statement fails for a reason of its own (a division by
    zero), so nothing but the parameter list could carry the bound value."""
    from herd_common.database import make_database

    engine, _, _, _ = make_database(PG_DSN)
    marker = f"pg-live-bound-{tag}"
    try:
        async with engine.connect() as conn:
            with pytest.raises(DBAPIError) as caught:
                await conn.execute(
                    text("SELECT 1 / 0 WHERE CAST(:v AS text) IS NOT NULL"), {"v": marker}
                )
    finally:
        await engine.dispose()
    assert "SELECT 1 / 0" in str(caught.value)
    assert marker not in str(caught.value)
    logging.getLogger("herd.test").exception("read failed", exc_info=caught.value)
    assert "read failed" in caplog.text
    assert marker not in caplog.text
