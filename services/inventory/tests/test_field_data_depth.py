"""A JSON object inventory stores is one it can answer back (issue #1842).

Unit: every request field that takes a JSON object (the walk
`herd_common.json_depth.request_object_fields` names them) is guarded by the one
depth bound, `JSON_OBJECT_MAX_DEPTH`; each takes a value at the bound and refuses
one level more, nested arrays, nested objects, or both, with the one `json_too_deep`
item (INV-COL-7); every response model that carries such a value serializes it at
the bound with room to spare.

Functional: through the real routes, one level past the bound is a 422 naming the
field and writes nothing, on every `field_data` route, the internal create, the
importers, and the device configuration create; the internal create stores a value
at the bound and answers it back. A row stored past the bound before the bound
existed (seeded through the session) is answered on every device read and write,
the internal create's repost included, without the top-level keys that nest past
the bound, every other key as stored, with `field_data_withheld` true and one
warning naming the device that carries no content in its message or its extras,
never a 500; every other device answers `field_data_withheld` false (INV-DEV-19). A
configuration version stored past the bound is refused with one fixed 409 by the
detail read, the internal latest read, the restore, which writes nothing, and the
immediate apply, which calls execution zero times; the version list is unaffected
(CFG-VER-3). Issue #1857: the diff refuses such a version with the same 409, on
either side, after its 404s; the admin export, JSON or CSV, leaves out a device whose
stored `field_data` nests past the bound, whole, with one warning naming it, counts
the devices it leaves out in its `X-Export-Skipped` header, and exports every other
device as stored, one at the bound included (INV-BULK-29). Each is seeded one past
the bound, at 300 levels, and at 2000, past the interpreter's recursion limit, where
the diff and the JSON export answered 500 and the CSV export wrote the value whole.
Issue #1861: a port stored past the bound is answered by its detail, its device's
port list (admin and non-admin), and its update by the device rule, with
`field_data_withheld` true and one warning naming the port, never a 500; seeded at
64, 255, 256, 300, and 2000 levels; one at the bound is answered whole; an update that
does not name `field_data` keeps the stored value (INV-PORT-12).

The Postgres side (the real `json` column stores a value at the bound and the routes
read it back; a row seeded past it reads by INV-DEV-19) is in
`test_bulk_import_reasons_live_pg.py`.
"""

import csv
import io
import json
import logging
import uuid
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device
from app.models.device_config_version import DeviceConfigVersion
from app.models.port import Port
from app.routers.devices import DeviceBatchResponse
from app.schemas.device import (
    DeviceCreate,
    DeviceResponse,
    DeviceUpdate,
    InternalDeviceCreate,
    PaginatedDeviceResponse,
)
from app.schemas.device_config import DeviceConfigVersionCreate, DeviceConfigVersionDetail
from app.schemas.port import BulkPortCreate, PortCreate, PortResponse, PortUpdate
from app.services.bulk_service import exportable_device_records
from herd_common.json_depth import (
    JSON_OBJECT_MAX_DEPTH,
    JSON_TOO_DEEP_MESSAGE,
    JSON_TOO_DEEP_TYPE,
    json_too_deep_refusal,
    request_object_fields,
)
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

_TOKEN = {"X-Internal-Token": "test-token"}
_ADMIN = {"sub": "00000000-0000-0000-0000-000000000001", "username": "admin", "role": "admin"}
_USER = {"sub": "00000000-0000-0000-0000-000000000002", "username": "user", "role": "user"}
_ID = "00000000-0000-0000-0000-0000000000a1"
# Written at the innermost level of every deep value: no answer and no log line may
# carry it.
_MARKER = "depth-marker-7c1f"
_WITHHELD = "device_field_data_withheld"


def _nested(levels: int, shape: str = "mixed") -> Any:
    """A JSON value `levels` levels deep (the value itself is level 1, the marker
    string adds none): arrays, objects, or the two alternating from an object."""
    value: Any = _MARKER
    for level in range(levels, 0, -1):
        if shape == "arrays":
            value = [value]
        elif shape == "objects" or level % 2:
            value = {"k": value}
        else:
            value = [value]
    return value


def _object(levels: int, shape: str = "mixed", **keys: Any) -> dict:
    """A JSON object `levels` levels deep, holding `keys` beside the deep branch."""
    return {**keys, "deep": _nested(levels - 1, shape)}


# Unit: the fields and the bound ---------------------------------------------------

# Every request field of inventory that takes a JSON object, with the smallest valid
# body of its schema. The walk must find exactly these, each guarded.
_OBJECT_FIELDS: dict[type[BaseModel], tuple[str, dict]] = {
    DeviceCreate: ("field_data", {"name": "d", "template_id": _ID, "topology_type": "PHYSICAL"}),
    DeviceUpdate: ("field_data", {}),
    InternalDeviceCreate: ("field_data", {"template_id": _ID, "reservation_id": _ID}),
    PortCreate: ("field_data", {"name": "p", "template_id": _ID}),
    BulkPortCreate: (
        "field_data",
        {"name_prefix": "p", "starting_index": 0, "instances": 1, "template_id": _ID},
    ),
    PortUpdate: ("field_data", {}),
    DeviceConfigVersionCreate: ("config", {}),
}


def test_every_request_object_field_is_guarded_by_the_depth_bound():
    assert request_object_fields(app) == {
        f"{schema.__name__}.{field}": True for schema, (field, _) in _OBJECT_FIELDS.items()
    }


@pytest.mark.parametrize("schema", list(_OBJECT_FIELDS), ids=lambda s: s.__name__)
@pytest.mark.parametrize("shape", ["arrays", "objects", "mixed"])
def test_an_object_at_the_bound_passes_and_one_level_more_is_refused(schema, shape):
    field, base = _OBJECT_FIELDS[schema]
    at_bound = _object(JSON_OBJECT_MAX_DEPTH, shape, a=1)
    assert getattr(schema.model_validate({**base, field: at_bound}), field) == at_bound
    with pytest.raises(ValidationError) as caught:
        schema.model_validate({**base, field: _object(JSON_OBJECT_MAX_DEPTH + 1, shape, a=1)})
    assert caught.value.errors(include_url=False, include_input=False) == [
        {"type": JSON_TOO_DEEP_TYPE, "loc": (field,), "msg": JSON_TOO_DEEP_MESSAGE}
    ]


def test_a_deep_branch_inside_a_long_list_is_found():
    """The walk counts depth, not size: one deep item after many shallow ones."""
    items = [{"n": i} for i in range(20_000)]
    PortUpdate.model_validate(
        {"field_data": {"items": [*items, _nested(JSON_OBJECT_MAX_DEPTH - 2)]}}
    )
    with pytest.raises(ValidationError):
        PortUpdate.model_validate(
            {"field_data": {"items": [*items, _nested(JSON_OBJECT_MAX_DEPTH - 1)]}}
        )


def test_a_value_far_past_the_recursion_limit_is_refused_by_its_depth():
    """No RecursionError: the depth is judged by an iterative walk, after the
    non-finite scan, which is iterative too."""
    with pytest.raises(ValidationError) as caught:
        DeviceUpdate.model_validate({"field_data": _object(100_000, "arrays")})
    assert [e["type"] for e in caught.value.errors()] == [JSON_TOO_DEEP_TYPE]


def test_a_value_too_deep_and_not_finite_keeps_the_non_finite_refusal():
    """The depth rule is judged after INV-COL-3's, so a value that rule refuses is
    refused as it was before the bound existed."""
    deep_nan = {"deep": _nested(JSON_OBJECT_MAX_DEPTH), "n": float("nan")}
    with pytest.raises(ValidationError) as caught:
        DeviceUpdate.model_validate({"field_data": deep_nan})
    assert [e["type"] for e in caught.value.errors()] == ["value_error"]


def _device_response(field_data: dict) -> DeviceResponse:
    return DeviceResponse(
        id=uuid.uuid4(),
        name="d",
        template_id=uuid.uuid4(),
        topology_type="CLOUD",
        status="RESERVED",
        field_data=field_data,
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )


def _port_response(field_data: dict) -> PortResponse:
    return PortResponse(
        id=uuid.uuid4(),
        name="p",
        device_id=uuid.uuid4(),
        template_id=uuid.uuid4(),
        field_data=field_data,
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )


def _config_detail(config: dict) -> DeviceConfigVersionDetail:
    return DeviceConfigVersionDetail(
        id=uuid.uuid4(),
        device_id=uuid.uuid4(),
        version_number=1,
        connection_type="Management",
        created_by=uuid.uuid4(),
        author_name="a",
        created_at="2026-01-01T00:00:00Z",
        config=config,
    )


# Each response model that answers a stored object, built around one object.
_RESPONSES = {
    "DeviceResponse": lambda value: _device_response(value),
    "PaginatedDeviceResponse": lambda value: PaginatedDeviceResponse(
        items=[_device_response(value)], total=1, skip=0, limit=50
    ),
    "DeviceBatchResponse": lambda value: DeviceBatchResponse(items=[_device_response(value)]),
    "PortResponse": lambda value: _port_response(value),
    "DeviceConfigVersionDetail": lambda value: _config_detail(value),
}


def _deepest_serialized(build) -> int:
    """The deepest object `build`'s response serializes to JSON, measured."""
    low, high = 1, 1_024
    while low < high:
        middle = (low + high + 1) // 2
        try:
            build(_object(middle, "objects")).model_dump_json()
        except ValueError:
            high = middle - 1
        else:
            low = middle
    return low


@pytest.mark.parametrize("name", list(_RESPONSES))
def test_every_response_serializes_an_object_at_the_bound_with_room_to_spare(name):
    """Pins the bound against the response models: an object at the bound serializes in
    each, and each serializes one at least three times as deep (today about 250
    levels), so a pydantic upgrade that lowers the serializer's limit near the bound
    fails here."""
    build = _RESPONSES[name]
    build(_object(JSON_OBJECT_MAX_DEPTH, "mixed")).model_dump_json()
    assert _deepest_serialized(build) >= 3 * JSON_OBJECT_MAX_DEPTH


# Functional: the routes ------------------------------------------------------------


async def _override_get_db():
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture(autouse=True)
async def _setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    from app.models.device_group import DeviceGroup

    async with TestSessionLocal() as session:
        session.add(DeviceGroup(name="No Pool", description="Default group"))
        await session.commit()
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(autouse=True)
def _driver_storage():
    with (
        patch("app.services.driver_service.upload_object"),
        patch("app.services.driver_service.delete_object"),
    ):
        yield


_caller: dict = {}


@pytest.fixture
async def client():
    _caller.clear()
    _caller.update(_ADMIN)
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: dict(_caller)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


_SECTIONS = [
    {
        "name": "S",
        "fields": [
            {"key": "image", "label": "Image", "type": "string"},
            {"key": "n", "label": "N", "type": "number"},
        ],
    }
]


async def _driver(client, connection_type: str) -> str:
    resp = await client.post(
        "/drivers",
        data={"name": f"drv-{uuid.uuid4().hex[:6]}", "connection_type": connection_type},
        files={"file": ("d.zip", io.BytesIO(b"PK\x03\x04x"), "application/zip")},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _template(client, template_type: str = "device") -> str:
    body: dict = {
        "name": f"tpl-{uuid.uuid4().hex[:6]}",
        "template_type": template_type,
        "vendor": "V",
        "model": "M",
        "sections": _SECTIONS,
    }
    if template_type == "device":
        body["driver_id"] = await _driver(client, "Management")
    elif template_type == "dynamic":
        body["driver_id"] = await _driver(client, "Hypervisor")
        with patch(
            "app.services.hypervisor_service.httpx.AsyncClient.get",
            new=AsyncMock(return_value=httpx.Response(200, json={"managed_by": None})),
        ):
            hypervisor = await client.post(
                "/hypervisors",
                json={
                    "name": f"hv-{uuid.uuid4().hex[:6]}",
                    "endpoint": "https://pve.example:8006",
                    "hypervisor_type": "proxmox",
                    "secret_id": str(uuid.uuid4()),
                },
            )
        assert hypervisor.status_code == 201, hypervisor.text
        body["hypervisor_id"] = hypervisor.json()["id"]
    resp = await client.post("/templates", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _count(model) -> int:
    async with TestSessionLocal() as session:
        return (await session.execute(select(func.count()).select_from(model))).scalar_one()


async def _stored_field_data(model, row_id: str) -> Any:
    async with TestSessionLocal() as session:
        return (await session.get(model, uuid.UUID(row_id))).field_data


def _refused(resp: httpx.Response, field: str) -> None:
    assert resp.status_code == 422, resp.text
    assert resp.json() == json_too_deep_refusal("body", field)
    assert _MARKER not in resp.text


async def test_the_internal_create_stores_an_object_at_the_bound_and_refuses_one_deeper(client):
    template_id = await _template(client, "dynamic")
    at_bound = _object(JSON_OBJECT_MAX_DEPTH, image="i")
    request_id = str(uuid.uuid4())
    body = {"template_id": template_id, "reservation_id": str(uuid.uuid4())}

    past = {**body, "request_id": str(uuid.uuid4())}
    past["field_data"] = _object(JSON_OBJECT_MAX_DEPTH + 1, image="i")
    _refused(await client.post("/devices/internal", headers=_TOKEN, json=past), "field_data")
    assert await _count(Device) == 0

    created = await client.post(
        "/devices/internal",
        headers=_TOKEN,
        json={**body, "request_id": request_id, "field_data": at_bound},
    )
    assert created.status_code == 201, created.text
    assert created.json()["field_data"] == at_bound
    device_id = created.json()["id"]
    assert await _stored_field_data(Device, device_id) == at_bound
    # Every read answers it back as stored.
    read = await client.get(f"/devices/{device_id}/internal", headers=_TOKEN)
    assert (read.status_code, read.json()["field_data"]) == (200, at_bound)
    # A repost with the same request id converges on the row, and one past the bound
    # with that id is refused before the fast path, writing nothing.
    again = await client.post(
        "/devices/internal",
        headers=_TOKEN,
        json={**body, "request_id": request_id, "field_data": at_bound},
    )
    assert (again.status_code, again.json()["id"]) == (201, device_id)
    _refused(
        await client.post(
            "/devices/internal",
            headers=_TOKEN,
            json={**past, "request_id": request_id},
        ),
        "field_data",
    )
    assert await _count(Device) == 1


async def test_every_admin_field_data_route_refuses_one_level_past_the_bound(client):
    template_id = await _template(client)
    port_template_id = await _template(client, "port")
    device = await client.post(
        "/devices",
        json={"name": "d", "template_id": template_id, "topology_type": "PHYSICAL"},
    )
    assert device.status_code == 201, device.text
    device_id = device.json()["id"]
    port = await client.post(
        f"/devices/{device_id}/ports", json={"name": "p0", "template_id": port_template_id}
    )
    assert port.status_code == 201, port.text
    port_id = port.json()["id"]
    past = _object(JSON_OBJECT_MAX_DEPTH + 1, image="i")
    at_bound = _object(JSON_OBJECT_MAX_DEPTH, image="i")

    cases = [
        (
            "POST",
            "/devices",
            {"name": "d2", "template_id": template_id, "topology_type": "PHYSICAL"},
        ),
        ("PUT", f"/devices/{device_id}", {}),
        ("POST", f"/devices/{device_id}/ports", {"name": "p1", "template_id": port_template_id}),
        (
            "POST",
            f"/devices/{device_id}/ports/bulk",
            {
                "name_prefix": "b",
                "starting_index": 0,
                "instances": 2,
                "template_id": port_template_id,
            },
        ),
        ("PUT", f"/ports/{port_id}", {}),
    ]
    for method, path, body in cases:
        _refused(
            await client.request(method, path, json={**body, "field_data": past}), "field_data"
        )
        # At the bound the depth rule passes, and the template's own rule answers for the
        # key it does not define (INV-FIELD-1): the route got past the request model.
        resp = await client.request(method, path, json={**body, "field_data": at_bound})
        assert (resp.status_code, resp.json()) == (422, {"detail": "Unknown fields: deep"}), path
    assert await _count(Device) == 1
    assert await _count(Port) == 1
    assert await _stored_field_data(Device, device_id) == {}
    assert await _stored_field_data(Port, port_id) == {}


async def _import(client, fmt: str, body: bytes) -> list[tuple]:
    resp = await client.post(
        "/devices/import",
        params={"format": fmt},
        files={"file": (f"f.{fmt}", io.BytesIO(body), "text/plain")},
    )
    assert resp.status_code == 200, resp.text
    assert _MARKER not in resp.text
    return [(r["identity"], r["action"], r["reason"]) for r in resp.json()["rows"]]


async def test_the_importers_reject_a_row_one_level_past_the_bound(client):
    template_id = await _template(client)
    async with TestSessionLocal() as session:
        from app.models.template import DeviceTemplate

        template_name = (await session.get(DeviceTemplate, uuid.UUID(template_id))).name
    reason = f"field_data: {JSON_TOO_DEEP_MESSAGE}"
    past = _object(JSON_OBJECT_MAX_DEPTH + 1, image="i")
    base = {"template_name": template_name, "topology_type": "PHYSICAL"}
    items = [
        {**base, "name": "deep", "field_data": past},
        {**base, "name": "fine", "field_data": {"image": "i"}},
    ]
    assert await _import(client, "json", json.dumps(items).encode()) == [
        ("deep", "reject", reason),
        ("fine", "create", None),
    ]
    cell = json.dumps(past).replace('"', '""')
    csv_body = (
        f'name,template_name,topology_type,field_data\ndeep2,{template_name},PHYSICAL,"{cell}"\n'
    )
    assert await _import(client, "csv", csv_body.encode()) == [("deep2", "reject", reason)]
    assert await _count(Device) == 1


async def test_a_config_version_one_level_past_the_bound_is_refused_and_stores_nothing(client):
    template_id = await _template(client)
    device = await client.post(
        "/devices",
        json={"name": "d", "template_id": template_id, "topology_type": "PHYSICAL"},
    )
    assert device.status_code == 201, device.text
    resp = await client.post(
        f"/devices/{device.json()['id']}/config-versions",
        json={"config": _object(JSON_OBJECT_MAX_DEPTH + 1, description="d")},
    )
    _refused(resp, "config")
    assert await _count(DeviceConfigVersion) == 0


# Functional: a row stored past the bound before the bound existed ------------------

# The stored field_data of a seeded deep row: a shallow key, a key at the bound (the
# object holding only it nests exactly JSON_OBJECT_MAX_DEPTH levels), and the deep key
# that makes the object too deep. The answer keeps the first two and leaves out the
# third (INV-DEV-19's per-key rule).
# Its innermost string is not the marker: it is answered.
_AT_BOUND_KEY = {
    "edge": json.loads(json.dumps(_nested(JSON_OBJECT_MAX_DEPTH - 1)).replace(_MARKER, "kept"))
}


def _stored_deep(levels: int) -> dict:
    return {"image": "i", **_AT_BOUND_KEY, "deep": _nested(levels - 1)}


_ANSWERED = {"image": "i", **_AT_BOUND_KEY}


async def _seed_deep_device(client, levels: int) -> tuple[str, str, dict]:
    """An instance device created with a shallow `field_data`, then given one `levels`
    deep through the session, as a row stored before the bound existed is. Returns
    the device id, another instance device's id, and the deep device's create body
    (its `request_id` included)."""
    template_id = await _template(client, "dynamic")
    # A request id, as the instance device a recipe's create made carries one.
    body = {
        "template_id": template_id,
        "reservation_id": str(uuid.uuid4()),
        "request_id": str(uuid.uuid4()),
        "field_data": {"image": "i"},
    }
    created = await client.post("/devices/internal", headers=_TOKEN, json=body)
    assert created.status_code == 201, created.text
    device_id = created.json()["id"]
    async with TestSessionLocal() as session:
        row = await session.get(Device, uuid.UUID(device_id))
        row.field_data = _stored_deep(levels)
        await session.commit()
    other = await client.post(
        "/devices/internal",
        headers=_TOKEN,
        json={
            "template_id": template_id,
            "reservation_id": str(uuid.uuid4()),
            "field_data": {"image": "other"},
        },
    )
    assert other.status_code == 201, other.text
    return device_id, other.json()["id"], body


_PLAIN_RECORD = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName"}


def _extras(record: logging.LogRecord) -> set[str]:
    """The attributes a record carries beyond a plain record's: what `extra=` gave."""
    return set(vars(record)) - _PLAIN_RECORD


def _withheld_records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "action", None) == _WITHHELD]


def _assert_one_warning(caplog, device_id: str) -> None:
    """Exactly one withheld warning, on the devices router's logger, in the fixed words
    naming the device by id, with the `action` and `device_id` extras and no other
    extra; no record of the answer, its message or any `extra` the formatter writes,
    carries the stored content."""
    records = _withheld_records(caplog)
    assert [
        (r.name, r.levelno, r.getMessage(), r.action, r.device_id, _extras(r)) for r in records
    ] == [
        (
            "app.routers.devices",
            logging.WARNING,
            f"Device {device_id} has a stored field_data nested deeper than 63 levels; "
            "answered without the keys that nest past it",
            _WITHHELD,
            device_id,
            {"action", "device_id"},
        )
    ]
    for record in caplog.records:
        assert _MARKER not in record.getMessage()
        assert _MARKER not in repr(vars(record))
    caplog.clear()


def _by_id(items: list[dict]) -> dict[str, dict]:
    return {item["id"]: item for item in items}


def _answer(item: dict) -> tuple[Any, bool]:
    return item["field_data"], item["field_data_withheld"]


@pytest.mark.parametrize("levels", [JSON_OBJECT_MAX_DEPTH + 1, 300], ids=["one-past", "300"])
async def test_every_device_read_answers_a_row_stored_past_the_bound_with_field_data_withheld(
    client, caplog, levels
):
    """300 levels is past what any response can serialize (each read answered 500
    before the rule); one past the bound is serializable and is withheld the same
    way, so no answer ever carries a value deeper than the bound. Only the deep key is
    left out: the shallow key and the key at the bound are answered, with
    `field_data_withheld` true; every other device answers false."""
    device_id, other_id, _ = await _seed_deep_device(client, levels)
    caplog.set_level(logging.INFO)

    listed = await client.get("/devices")
    assert listed.status_code == 200, listed.text
    items = _by_id(listed.json()["items"])
    assert _answer(items[device_id]) == (_ANSWERED, True)
    assert _answer(items[other_id]) == ({"image": "other"}, False)
    assert _MARKER not in listed.text
    _assert_one_warning(caplog, device_id)

    for path, headers in (
        (f"/devices/{device_id}", {}),
        (f"/devices/{device_id}/internal", _TOKEN),
    ):
        resp = await client.get(path, headers=headers)
        assert (resp.status_code, _answer(resp.json())) == (200, (_ANSWERED, True)), path
        _assert_one_warning(caplog, device_id)
    other = await client.get(f"/devices/{other_id}/internal", headers=_TOKEN)
    assert _answer(other.json()) == ({"image": "other"}, False)
    assert _withheld_records(caplog) == []

    batch = await client.post("/devices/batch", json={"device_ids": [device_id, other_id]})
    assert batch.status_code == 200, batch.text
    items = _by_id(batch.json()["items"])
    assert (_answer(items[device_id]), _answer(items[other_id])) == (
        (_ANSWERED, True),
        ({"image": "other"}, False),
    )
    _assert_one_warning(caplog, device_id)

    # A non-admin who can see the row reads it the same way.
    _caller.clear()
    _caller.update(_USER)
    visible = AsyncMock(return_value={uuid.UUID(device_id), uuid.UUID(other_id)})
    with patch("app.routers.devices._resolve_visible_device_ids", new=visible):
        batch = await client.post("/devices/batch", json={"device_ids": [device_id]})
    assert (batch.status_code, _answer(batch.json()["items"][0])) == (200, (_ANSWERED, True))
    _assert_one_warning(caplog, device_id)
    _caller.clear()
    _caller.update(_ADMIN)

    # The stored value is untouched by the reads.
    assert await _stored_field_data(Device, device_id) == _stored_deep(levels)


async def test_a_write_to_a_row_stored_past_the_bound_answers_it_withheld_and_never_500(
    client, caplog
):
    device_id, _, _ = await _seed_deep_device(client, 300)
    caplog.set_level(logging.INFO)

    status = await client.post(
        f"/devices/{device_id}/status", headers=_TOKEN, json={"status": "AVAILABLE"}
    )
    assert (status.status_code, status.json()["status"], _answer(status.json())) == (
        200,
        "AVAILABLE",
        (_ANSWERED, True),
    )
    _assert_one_warning(caplog, device_id)

    renamed = await client.put(f"/devices/{device_id}", json={"name": "renamed"})
    assert (renamed.status_code, renamed.json()["name"], _answer(renamed.json())) == (
        200,
        "renamed",
        (_ANSWERED, True),
    )
    _assert_one_warning(caplog, device_id)
    assert await _stored_field_data(Device, device_id) == _stored_deep(300)

    # An update that names field_data replaces the stored object (INV-DEV-9): the
    # row is answered in full again, with no warning.
    healed = await client.put(f"/devices/{device_id}", json={"field_data": {"image": "new"}})
    assert (healed.status_code, _answer(healed.json())) == (200, ({"image": "new"}, False))
    assert _withheld_records(caplog) == []
    assert await _stored_field_data(Device, device_id) == {"image": "new"}


async def test_an_internal_repost_onto_a_row_stored_past_the_bound_answers_it_withheld(
    client, caplog
):
    """A repost with the row's `request_id` takes the fast path to the existing row
    (INV-DYN-4): 201 with the same id, the stored value unchanged, the answer by the
    read rule, never the 500 it used to be past 255 levels."""
    device_id, _, body = await _seed_deep_device(client, 300)
    caplog.set_level(logging.INFO)
    again = await client.post("/devices/internal", headers=_TOKEN, json=body)
    assert (again.status_code, again.json()["id"], _answer(again.json())) == (
        201,
        device_id,
        (_ANSWERED, True),
    )
    _assert_one_warning(caplog, device_id)
    assert await _stored_field_data(Device, device_id) == _stored_deep(300)
    assert await _count(Device) == 2


async def test_a_row_stored_at_the_bound_is_answered_in_full_with_no_warning(client, caplog):
    device_id, _, _ = await _seed_deep_device(client, JSON_OBJECT_MAX_DEPTH)
    caplog.set_level(logging.WARNING)
    resp = await client.get(f"/devices/{device_id}")
    assert (resp.status_code, _answer(resp.json())) == (
        200,
        (_stored_deep(JSON_OBJECT_MAX_DEPTH), False),
    )
    assert _withheld_records(caplog) == []


async def test_every_device_answer_says_field_data_withheld_false_for_an_ordinary_row(client):
    """The flag is in every route's answer, and false for a row within the bound: the
    create, the update, the single, internal, and list reads, the batch, the status
    write, and the internal create."""
    template_id = await _template(client)
    created = await client.post(
        "/devices",
        json={"name": "d", "template_id": template_id, "topology_type": "PHYSICAL"},
    )
    assert (created.status_code, created.json()["field_data_withheld"]) == (201, False)
    device_id = created.json()["id"]
    answers = [
        await client.put(f"/devices/{device_id}", json={"name": "d2"}),
        await client.get(f"/devices/{device_id}"),
        await client.get(f"/devices/{device_id}/internal", headers=_TOKEN),
        await client.post(
            f"/devices/{device_id}/status", headers=_TOKEN, json={"status": "AVAILABLE"}
        ),
    ]
    for resp in answers:
        assert (resp.status_code, resp.json()["field_data_withheld"]) == (200, False), resp.url
    listed = await client.get("/devices")
    batch = await client.post("/devices/batch", json={"device_ids": [device_id]})
    for resp in (listed, batch):
        assert [i["field_data_withheld"] for i in resp.json()["items"]] == [False]
    dynamic = await _template(client, "dynamic")
    instance = await client.post(
        "/devices/internal",
        headers=_TOKEN,
        json={"template_id": dynamic, "reservation_id": str(uuid.uuid4())},
    )
    assert (instance.status_code, instance.json()["field_data_withheld"]) == (201, False)


async def test_the_list_and_the_delete_reach_a_row_stored_past_the_bound(client):
    """The way an admin finds and removes such a row (INV-DEV-19): the list shows it by
    id with its field_data withheld, and the delete removes it."""
    device_id, _, _ = await _seed_deep_device(client, 300)
    listed = await client.get("/devices", params={"limit": 500})
    assert listed.status_code == 200, listed.text
    assert _answer(_by_id(listed.json()["items"])[device_id]) == (_ANSWERED, True)
    # The reservations check of the delete guard (INV-DEL-1) answers "not in use".
    with patch("app.routers.devices.assert_device_deletable", new=AsyncMock(return_value=[])):
        deleted = await client.delete(f"/devices/{device_id}")
    assert deleted.status_code == 204, deleted.text
    assert (await client.get(f"/devices/{device_id}")).status_code == 404
    assert await _count(Device) == 1


# Functional: a configuration version stored past the bound (CFG-VER-3) -------------


async def _seed_config_version(device_id: str, config: dict, version_number: int = 1) -> str:
    async with TestSessionLocal() as session:
        version = DeviceConfigVersion(
            device_id=uuid.UUID(device_id),
            version_number=version_number,
            connection_type="Management",
            config=config,
            created_by=uuid.UUID(_ADMIN["sub"]),
            author_name="admin",
        )
        session.add(version)
        await session.commit()
        return str(version.id)


_CONFIG_REFUSAL = {
    "detail": "Stored configuration is nested deeper than 63 levels and cannot be read or "
    "restored; create a new version to replace it"
}


@pytest.mark.parametrize("levels", [JSON_OBJECT_MAX_DEPTH + 1, 300], ids=["one-past", "300"])
async def test_a_config_version_stored_past_the_bound_is_refused_with_a_fixed_409(
    client, caplog, levels
):
    """A config is one object a driver is given whole, so it is never answered with keys
    left out: the detail read, the internal latest read, and the restore answer the
    same fixed 409, the restore before any write; the list and the device read are
    unaffected. 300 levels used to commit a restored row and then answer 500."""
    template_id = await _template(client)
    device = await client.post(
        "/devices",
        json={"name": "d", "template_id": template_id, "topology_type": "PHYSICAL"},
    )
    device_id = device.json()["id"]
    stored = {"description": "d", "deep": _nested(levels - 1)}
    version_id = await _seed_config_version(device_id, stored)
    base = f"/devices/{device_id}/config-versions"
    caplog.set_level(logging.INFO)

    for method, path, headers, body in (
        ("GET", f"{base}/{version_id}", {}, None),
        ("GET", f"{base}/latest/internal", {"X-Internal-Token": "test-token"}, None),
        ("POST", f"{base}/{version_id}/restore", {}, {}),
    ):
        # The restore's later checks are passed (no blocking reservation, the schema
        # accepts the config), so only the depth refusal stands between this restore and
        # its write, and the row count below is what proves it ran first.
        with (
            patch(
                "app.routers.device_configs.find_blocking_reservations_for_device",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "app.routers.device_configs._validate_config_for_device",
                new=AsyncMock(return_value=None),
            ),
        ):
            resp = await client.request(method, path, headers=headers, json=body)
        assert (resp.status_code, resp.json()) == (409, _CONFIG_REFUSAL), path
        records = [
            r for r in caplog.records if getattr(r, "action", None) == "config_version_too_deep"
        ]
        assert [(r.levelno, r.version_id, r.device_id) for r in records] == [
            (logging.WARNING, version_id, device_id)
        ]
        for record in caplog.records:
            assert _MARKER not in repr(vars(record))
        caplog.clear()
    assert await _count(DeviceConfigVersion) == 1
    async with TestSessionLocal() as session:
        assert (await session.get(DeviceConfigVersion, uuid.UUID(version_id))).config == stored

    listed = await client.get(base)
    assert (listed.status_code, [i["id"] for i in listed.json()["items"]]) == (200, [version_id])
    assert (await client.get(f"/devices/{device_id}")).status_code == 200


async def test_a_config_version_stored_at_the_bound_is_read_and_restored(client):
    template_id = await _template(client)
    device = await client.post(
        "/devices",
        json={"name": "d", "template_id": template_id, "topology_type": "PHYSICAL"},
    )
    device_id = device.json()["id"]
    stored = {"description": "d", "deep": _nested(JSON_OBJECT_MAX_DEPTH - 1)}
    version_id = await _seed_config_version(device_id, stored)
    base = f"/devices/{device_id}/config-versions"
    read = await client.get(f"{base}/{version_id}")
    assert (read.status_code, read.json()["config"]) == (200, stored)
    latest = await client.get(f"{base}/latest/internal", headers={"X-Internal-Token": "test-token"})
    assert (latest.status_code, latest.json()["config"]) == (200, stored)
    # Past the depth rule, the restore re-validates the config against today's schema
    # (CFG-VER-3), whose own refusal (the Management schema defines no `deep`) answers
    # here: the route got past the depth check.
    with patch(
        "app.routers.device_configs.find_blocking_reservations_for_device",
        new=AsyncMock(return_value=[]),
    ):
        restored = await client.post(f"{base}/{version_id}/restore", json={})
    assert (restored.status_code, restored.json()) == (
        422,
        {
            "detail": "device 'd': config failed schema validation at the top level: does "
            "not allow the field 'deep'"
        },
    )


class _Execution:
    """Execution's `POST /execute` as the immediate apply calls it: records each call and
    answers a successful run."""

    def __init__(self):
        self.calls: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json, headers=None):
        self.calls.append(json)
        return httpx.Response(200, json={"id": str(uuid.uuid4()), "status": "SUCCESS"})


@pytest.mark.parametrize(
    "levels,refused",
    [(JSON_OBJECT_MAX_DEPTH, False), (JSON_OBJECT_MAX_DEPTH + 1, True), (300, True)],
    ids=["at-bound", "one-past", "300"],
)
async def test_an_immediate_apply_of_a_version_stored_past_the_bound_is_the_fixed_409(
    client, caplog, levels, refused
):
    """The apply forwards the config whole to execution, so a version stored past the
    bound is refused with the fixed 409 before any call to execution, with no job and
    the version's apply record unchanged; a version at the bound still applies."""
    from app.models.device_config_apply_job import DeviceConfigApplyJob

    template_id = await _template(client)
    device = await client.post(
        "/devices",
        json={"name": "d", "template_id": template_id, "topology_type": "PHYSICAL"},
    )
    device_id = device.json()["id"]
    stored = {"description": "d", "deep": _nested(levels - 1)}
    version_id = await _seed_config_version(device_id, stored)
    execution = _Execution()
    caplog.set_level(logging.INFO)

    with patch("app.routers.device_configs.httpx.AsyncClient", lambda **kw: execution):
        resp = await client.post(f"/devices/{device_id}/config-versions/{version_id}/apply")

    records = [r for r in caplog.records if getattr(r, "action", None) == "config_version_too_deep"]
    async with TestSessionLocal() as session:
        version = await session.get(DeviceConfigVersion, uuid.UUID(version_id))
    assert await _count(DeviceConfigApplyJob) == 0
    if refused:
        assert (resp.status_code, resp.json()) == (409, _CONFIG_REFUSAL)
        assert execution.calls == []
        assert version.last_apply_run_id is None
        assert [(r.levelno, r.version_id, r.device_id) for r in records] == [
            (logging.WARNING, version_id, device_id)
        ]
    else:
        assert (resp.status_code, resp.json()["status"]) == (200, "success"), resp.text
        assert [call["method_kwargs"] for call in execution.calls] == [stored]
        assert version.last_apply_run_id is not None
        assert records == []


# Functional: the export and the diff of a row stored past the bound (issue #1857) ---

# The levels a seeded row is given: one past the bound; 300, past what any response
# model serializes; and 2000, past the interpreter's recursion limit, where the JSON
# export's and the diff's `json.dumps` (indented, so pure Python on 3.12) raised
# RecursionError and answered 500.
_PAST_BOUND_LEVELS = [JSON_OBJECT_MAX_DEPTH + 1, 300, 2000]
_LEFT_OUT = "device_left_out_of_export"


def _at_bound_value(innermost: str) -> dict:
    """A field_data nesting exactly JSON_OBJECT_MAX_DEPTH levels, whose innermost
    string is `innermost`, not the marker: it is exported."""
    return json.loads(json.dumps(_stored_deep(JSON_OBJECT_MAX_DEPTH)).replace(_MARKER, innermost))


async def _seed_export_devices(client, levels: int) -> dict[str, str]:
    """Three devices of one template, no request id (so each is exported): `b-deep`,
    given a field_data `levels` deep through the session as a row stored before the
    bound was, `a-edge` at the bound, and `c-other` shallow. Returns name to id."""
    template_id = await _template(client)
    ids = {}
    for name in ("a-edge", "b-deep", "c-other"):
        created = await client.post(
            "/devices",
            json={
                "name": name,
                "template_id": template_id,
                "topology_type": "PHYSICAL",
                "field_data": {"image": name},
            },
        )
        assert created.status_code == 201, created.text
        ids[name] = created.json()["id"]
    async with TestSessionLocal() as session:
        for name, value in (
            ("a-edge", _at_bound_value("edge")),
            ("b-deep", _stored_deep(levels)),
        ):
            (await session.get(Device, uuid.UUID(ids[name]))).field_data = value
        await session.commit()
    return ids


def _export_items(resp: httpx.Response, fmt: str) -> list[tuple[str, Any]]:
    """Each exported device's name and field_data, in the file's order."""
    if fmt == "json":
        return [(item["name"], item["field_data"]) for item in resp.json()["items"]]
    return [
        (row["name"], json.loads(row["field_data"]))
        for row in csv.DictReader(io.StringIO(resp.text))
    ]


@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("levels", _PAST_BOUND_LEVELS, ids=["one-past", "300", "2000"])
async def test_the_export_leaves_out_a_row_stored_past_the_bound_with_one_warning(
    client, caplog, fmt, levels
):
    """The row is left out whole, never emptied or with keys left out, and the export
    answers 200 with every other device as stored and `X-Export-Skipped: 1`; the body
    is byte for byte the one the export gives once that row is gone, which says `0`.
    One warning names the row by id, never its content, and nothing is written."""
    ids = await _seed_export_devices(client, levels)
    caplog.set_level(logging.INFO)

    resp = await client.get("/devices/export", params={"format": fmt})
    assert resp.status_code == 200, resp.text
    assert resp.headers["x-export-skipped"] == "1"
    assert _export_items(resp, fmt) == [
        ("a-edge", _at_bound_value("edge")),
        ("c-other", {"image": "c-other"}),
    ]
    assert _MARKER not in resp.text
    records = [r for r in caplog.records if getattr(r, "action", None) == _LEFT_OUT]
    assert [(r.levelno, r.device_id) for r in records] == [(logging.WARNING, ids["b-deep"])]
    for record in caplog.records:
        assert _MARKER not in record.getMessage()
        assert _MARKER not in repr(vars(record))
    assert await _count(Device) == 3
    assert await _stored_field_data(Device, ids["b-deep"]) == _stored_deep(levels)

    async with TestSessionLocal() as session:
        await session.delete(await session.get(Device, uuid.UUID(ids["b-deep"])))
        await session.commit()
    caplog.clear()
    without = await client.get("/devices/export", params={"format": fmt})
    assert (without.status_code, without.content) == (200, resp.content)
    assert without.headers["x-export-skipped"] == "0"
    assert [r for r in caplog.records if getattr(r, "action", None) == _LEFT_OUT] == []


@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_the_export_carries_a_row_stored_at_the_bound_whole_with_no_warning(
    client, caplog, fmt
):
    """The rule's other side: a field_data at the bound, deep key and all, is exported
    as stored. Only the row seeded one past the bound is left out."""
    ids = await _seed_export_devices(client, JSON_OBJECT_MAX_DEPTH + 1)
    async with TestSessionLocal() as session:
        (await session.get(Device, uuid.UUID(ids["b-deep"]))).field_data = _at_bound_value("b")
        await session.commit()
    caplog.set_level(logging.INFO)
    resp = await client.get("/devices/export", params={"format": fmt})
    assert resp.status_code == 200, resp.text
    assert _export_items(resp, fmt) == [
        ("a-edge", _at_bound_value("edge")),
        ("b-deep", _at_bound_value("b")),
        ("c-other", {"image": "c-other"}),
    ]
    assert resp.headers["x-export-skipped"] == "0"
    assert [r for r in caplog.records if getattr(r, "action", None) == _LEFT_OUT] == []


@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("left_out", [0, 1, 3])
async def test_the_export_counts_the_devices_it_leaves_out_in_x_export_skipped(
    client, caplog, fmt, left_out
):
    """`X-Export-Skipped` is the number of devices the export left out for depth, `0`
    when none is, never the number it kept: two devices within the bound are kept
    beside `left_out` devices seeded past it at 64, 300, and 2000 levels, each named
    by one warning. The template export leaves nothing out and carries no such
    header."""
    template_id = await _template(client)
    ids = {}
    for name in ("kept-1", "kept-2", *(f"past-{i}" for i in range(left_out))):
        created = await client.post(
            "/devices",
            json={
                "name": name,
                "template_id": template_id,
                "topology_type": "PHYSICAL",
                "field_data": {"image": name},
            },
        )
        assert created.status_code == 201, created.text
        ids[name] = created.json()["id"]
    async with TestSessionLocal() as session:
        for i in range(left_out):
            row = await session.get(Device, uuid.UUID(ids[f"past-{i}"]))
            row.field_data = _stored_deep(_PAST_BOUND_LEVELS[i])
        await session.commit()
    caplog.set_level(logging.INFO)

    resp = await client.get("/devices/export", params={"format": fmt})
    assert resp.status_code == 200, resp.text
    assert resp.headers["x-export-skipped"] == str(left_out)
    assert _export_items(resp, fmt) == [
        ("kept-1", {"image": "kept-1"}),
        ("kept-2", {"image": "kept-2"}),
    ]
    records = [r for r in caplog.records if getattr(r, "action", None) == _LEFT_OUT]
    assert [r.device_id for r in records] == [ids[f"past-{i}"] for i in range(left_out)]
    templates = await client.get("/templates/export", params={"format": fmt})
    assert templates.status_code == 200, templates.text
    assert "x-export-skipped" not in templates.headers


def test_the_export_keeps_a_record_exactly_when_its_field_data_is_within_the_bound(caplog):
    """Unit: the choice of records, by depth alone, in the order given, for any stored
    value a json column can hold, and the number left out; one warning per left-out
    record, naming its id."""
    caplog.set_level(logging.INFO)
    rows = [
        (uuid.uuid4(), {"name": "at", "field_data": _nested(JSON_OBJECT_MAX_DEPTH, "objects")}),
        (uuid.uuid4(), {"name": "past", "field_data": _nested(JSON_OBJECT_MAX_DEPTH + 1)}),
        (uuid.uuid4(), {"name": "list", "field_data": _nested(JSON_OBJECT_MAX_DEPTH, "arrays")}),
        (uuid.uuid4(), {"name": "far", "field_data": _nested(100_000, "arrays")}),
        (uuid.uuid4(), {"name": "flat", "field_data": {}}),
        (
            uuid.uuid4(),
            {"name": "list-past", "field_data": _nested(JSON_OBJECT_MAX_DEPTH + 1, "arrays")},
        ),
        (uuid.uuid4(), {"name": "shallow", "field_data": {"a": [1, {"b": 2}]}}),
    ]
    kept, left_out = exportable_device_records(rows)
    assert [record["name"] for record in kept] == ["at", "list", "flat", "shallow"]
    assert left_out == 3
    assert all(kept[i] is rows[j][1] for i, j in ((0, 0), (1, 2), (2, 4), (3, 6)))
    records = [r for r in caplog.records if getattr(r, "action", None) == _LEFT_OUT]
    assert [(r.levelno, r.device_id) for r in records] == [
        (logging.WARNING, str(rows[i][0])) for i in (1, 3, 5)
    ]


@pytest.mark.parametrize("levels", _PAST_BOUND_LEVELS, ids=["one-past", "300", "2000"])
async def test_a_diff_with_a_version_stored_past_the_bound_is_the_fixed_409(client, caplog, levels):
    """Either side, `from` or `to`, answers the detail read's fixed 409, never a diff of
    the deep config and never a 500; one warning names the deep version. With both
    sides deep, `from` is the one refused and named. An unknown version on the other
    side is still the 404, ahead of the depth rule. Nothing is written."""
    template_id = await _template(client)
    device = await client.post(
        "/devices",
        json={"name": "d", "template_id": template_id, "topology_type": "PHYSICAL"},
    )
    device_id = device.json()["id"]
    stored = {"description": "d", "deep": _nested(levels - 1)}
    deep_id = await _seed_config_version(device_id, stored, 1)
    shallow_id = await _seed_config_version(device_id, {"description": "s"}, 2)
    deep_too_id = await _seed_config_version(device_id, stored, 3)
    base = f"/devices/{device_id}/config-versions/diff"
    caplog.set_level(logging.INFO)

    def too_deep_warnings() -> list[tuple]:
        return [
            (r.levelno, r.version_id, r.device_id)
            for r in caplog.records
            if getattr(r, "action", None) == "config_version_too_deep"
        ]

    for a, b, named in (
        (deep_id, shallow_id, deep_id),
        (shallow_id, deep_id, deep_id),
        (deep_too_id, deep_id, deep_too_id),
        (deep_id, deep_id, deep_id),
    ):
        resp = await client.get(base, params={"from": a, "to": b})
        assert (resp.status_code, resp.json()) == (409, _CONFIG_REFUSAL), (a, b)
        assert too_deep_warnings() == [(logging.WARNING, named, device_id)]
        for record in caplog.records:
            assert _MARKER not in repr(vars(record))
        caplog.clear()

    unknown = str(uuid.uuid4())
    for a, b in ((deep_id, unknown), (unknown, deep_id)):
        resp = await client.get(base, params={"from": a, "to": b})
        assert (resp.status_code, resp.json()) == (404, {"detail": "Config version not found"})
    assert too_deep_warnings() == []

    assert await _count(DeviceConfigVersion) == 3
    async with TestSessionLocal() as session:
        assert (await session.get(DeviceConfigVersion, uuid.UUID(deep_id))).config == stored


async def test_a_diff_with_a_version_stored_at_the_bound_is_answered(client, caplog):
    template_id = await _template(client)
    device = await client.post(
        "/devices",
        json={"name": "d", "template_id": template_id, "topology_type": "PHYSICAL"},
    )
    device_id = device.json()["id"]
    at_bound = {"description": "d", "deep": _nested(JSON_OBJECT_MAX_DEPTH - 1)}
    at_id = await _seed_config_version(device_id, at_bound, 1)
    other_id = await _seed_config_version(device_id, {"description": "d"}, 2)
    base = f"/devices/{device_id}/config-versions/diff"
    caplog.set_level(logging.INFO)

    same = await client.get(base, params={"from": at_id, "to": at_id})
    assert (same.status_code, same.json()["diff"]) == (200, "")
    resp = await client.get(base, params={"from": at_id, "to": other_id})
    assert resp.status_code == 200, resp.text
    lines = resp.json()["diff"].splitlines()
    assert lines[:2] == ["--- v1", "+++ v2"]
    # Every line of the deep branch is a removal: the whole config was rendered.
    assert sum(1 for line in lines if line.startswith("-") and _MARKER in line) == 1
    assert [
        r for r in caplog.records if getattr(r, "action", None) == "config_version_too_deep"
    ] == []


# Functional: a port stored past the bound (INV-PORT-12, issue #1861) ---------------

_PORT_WITHHELD = "port_field_data_withheld"
# One past the bound; 255 and 256, the two sides of what pydantic serializes in a
# PortResponse (every port answer was a 500 from 256 on); 300; and 2000, past the
# interpreter's recursion limit.
_PORT_PAST_BOUND = [64, 255, 256, 300, 2000]


async def _seed_deep_port(client, levels: int) -> tuple[str, str, str]:
    """A device with two ports, `deep` given a field_data `levels` deep through the
    session, as a row stored before the bound was, and `other` shallow. Returns the
    device id, the deep port's id, and the other port's id."""
    device_template = await _template(client)
    port_template = await client.post(
        "/templates",
        json={
            "name": f"pt-{uuid.uuid4().hex[:6]}",
            "template_type": "port",
            "vendor": "V",
            "model": "M",
            "sections": _SECTIONS,
        },
    )
    assert port_template.status_code == 201, port_template.text
    device = await client.post(
        "/devices",
        json={"name": "d", "template_id": device_template, "topology_type": "PHYSICAL"},
    )
    assert device.status_code == 201, device.text
    device_id = device.json()["id"]
    ids = []
    for name, field_data in (("deep", {"image": "i"}), ("other", {"image": "other"})):
        port = await client.post(
            f"/devices/{device_id}/ports",
            json={
                "name": name,
                "template_id": port_template.json()["id"],
                "field_data": field_data,
            },
        )
        assert port.status_code == 201, port.text
        assert port.json()["field_data_withheld"] is False
        ids.append(port.json()["id"])
    async with TestSessionLocal() as session:
        (await session.get(Port, uuid.UUID(ids[0]))).field_data = _stored_deep(levels)
        await session.commit()
    return device_id, ids[0], ids[1]


def _assert_one_port_warning(caplog, port_id: str) -> None:
    """Exactly one withheld warning, naming the port by id in the device warning's
    words; no record, its message or any `extra`, carries the stored content."""
    records = [r for r in caplog.records if getattr(r, "action", None) == _PORT_WITHHELD]
    assert [(r.levelno, r.port_id, r.getMessage()) for r in records] == [
        (
            logging.WARNING,
            port_id,
            f"Port {port_id} has a stored field_data nested deeper than 63 levels; "
            "answered without the keys that nest past it",
        )
    ]
    for record in caplog.records:
        assert _MARKER not in record.getMessage()
        assert _MARKER not in repr(vars(record))
    caplog.clear()


@pytest.mark.parametrize("levels", _PORT_PAST_BOUND, ids=[str(n) for n in _PORT_PAST_BOUND])
async def test_every_port_read_answers_a_row_stored_past_the_bound_with_field_data_withheld(
    client, caplog, levels
):
    """The detail and the device's port list, for an admin and for a non-admin who can
    see the device: only the deep key is left out, `field_data_withheld` is true, one
    warning names the port; the shallow port beside it answers as stored with the flag
    false; the stored value is not changed."""
    device_id, port_id, other_id = await _seed_deep_port(client, levels)
    caplog.set_level(logging.INFO)

    # A non-admin's answer masks the kept keys as INV-RED-1 says: `edge` is a key no
    # template field defines.
    for role, answered in (
        (_ADMIN, _ANSWERED),
        (_USER, {"image": "i", "edge": "********"}),
    ):
        _caller.clear()
        _caller.update(role)
        visible = AsyncMock(return_value={uuid.UUID(device_id)})
        with patch("app.routers.ports._resolve_visible_device_ids", new=visible):
            detail = await client.get(f"/ports/{port_id}")
            assert (detail.status_code, _answer(detail.json())) == (200, (answered, True))
            assert _MARKER not in detail.text
            _assert_one_port_warning(caplog, port_id)

            listed = await client.get(f"/devices/{device_id}/ports")
            assert listed.status_code == 200, listed.text
            items = _by_id(listed.json())
            assert _answer(items[port_id]) == (answered, True)
            assert _answer(items[other_id]) == ({"image": "other"}, False)
            assert _MARKER not in listed.text
            _assert_one_port_warning(caplog, port_id)

            other = await client.get(f"/ports/{other_id}")
            assert _answer(other.json()) == ({"image": "other"}, False)
            assert [r for r in caplog.records if getattr(r, "action", None) == _PORT_WITHHELD] == []
    _caller.clear()
    _caller.update(_ADMIN)
    assert await _stored_field_data(Port, port_id) == _stored_deep(levels)


async def test_a_port_with_two_keys_past_the_bound_is_answered_with_one_warning(client, caplog):
    """Two top-level keys nest past the bound: both are left out, the shallow keys kept,
    and each answer logs one warning for the port, never one per key left out."""
    device_id, port_id, _ = await _seed_deep_port(client, 300)
    stored = {**_stored_deep(300), "deeper": _nested(JSON_OBJECT_MAX_DEPTH)}
    async with TestSessionLocal() as session:
        (await session.get(Port, uuid.UUID(port_id))).field_data = stored
        await session.commit()
    caplog.set_level(logging.INFO)

    detail = await client.get(f"/ports/{port_id}")
    assert (detail.status_code, _answer(detail.json())) == (200, (_ANSWERED, True))
    _assert_one_port_warning(caplog, port_id)
    listed = await client.get(f"/devices/{device_id}/ports")
    assert _answer(_by_id(listed.json())[port_id]) == (_ANSWERED, True)
    _assert_one_port_warning(caplog, port_id)
    assert await _stored_field_data(Port, port_id) == stored


async def test_a_port_stored_at_the_bound_is_answered_whole_with_no_warning(client, caplog):
    """63 levels, the bound as a number (not read from the helper, so a change of the
    bound fails here), is answered whole; 64 is the first level withheld."""
    device_id, port_id, _ = await _seed_deep_port(client, 63)
    caplog.set_level(logging.INFO)
    detail = await client.get(f"/ports/{port_id}")
    assert _answer(detail.json()) == (_stored_deep(63), False)
    listed = await client.get(f"/devices/{device_id}/ports")
    assert _answer(_by_id(listed.json())[port_id]) == (_stored_deep(63), False)
    assert [r for r in caplog.records if getattr(r, "action", None) == _PORT_WITHHELD] == []


async def test_a_port_update_keeps_a_withheld_value_unless_it_names_field_data(client, caplog):
    """A PUT that does not name `field_data` (a rename) leaves the stored value as it
    is and answers it withheld, so no answered copy is written back; a PUT that names
    `field_data` replaces the whole object, as a device's update does (INV-DEV-9), and
    answers the flag false."""
    _, port_id, _ = await _seed_deep_port(client, 300)
    caplog.set_level(logging.INFO)

    with patch("app.services.port_service.assert_port_uncabled", new=AsyncMock()) as uncabled:
        renamed = await client.put(f"/ports/{port_id}", json={"name": "renamed"})
    assert uncabled.await_count == 1
    assert renamed.status_code == 200, renamed.text
    assert (renamed.json()["name"], _answer(renamed.json())) == ("renamed", (_ANSWERED, True))
    _assert_one_port_warning(caplog, port_id)
    assert await _stored_field_data(Port, port_id) == _stored_deep(300)

    replaced = await client.put(f"/ports/{port_id}", json={"field_data": {"image": "new"}})
    assert replaced.status_code == 200, replaced.text
    assert _answer(replaced.json()) == ({"image": "new"}, False)
    assert [r for r in caplog.records if getattr(r, "action", None) == _PORT_WITHHELD] == []
    assert await _stored_field_data(Port, port_id) == {"image": "new"}
