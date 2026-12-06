"""Every request string inventory takes is classified, and each one bound for a text
column refuses a NUL character (issue #1764, INV-COL-6).

PostgreSQL refuses a NUL in a bound text value (SQLSTATE 22021), in a write or in a
WHERE clause; SQLite takes one, so these unit tests pin the refusal at the request.
Inventory's own copy of the rule (`app/schemas/column_bounds.py`, `_refuse_nul`, with
its own wording, section 8.17) guards the fields it covered before issue #1764; the
shared `herd_common.column_text` refusal guards the rest. `CLASSIFICATION` is the
space: the walk over the app's routes (`request_text_fields`) must find exactly these
leaves, and each leaf classified as bound for a text or jsonb column must carry one of
the two refusals.
"""

import io
import uuid

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device_config_version import DeviceConfigVersion
from app.models.driver_package import DriverPackage
from app.schemas import column_bounds
from app.services.driver_service import FILENAME_NUL_DETAIL
from herd_common.column_text import (
    FILE,
    FIXED_SET,
    JSON_COLUMN,
    NUL_TEXT_MESSAGE,
    NUL_TEXT_TYPE,
    OWN_RULE,
    TEXT_COLUMN,
    THROUGH_A_DRIVER,
    classification_problems,
    request_text_fields,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

_JSON = (JSON_COLUMN, "a json column, which stores a NUL escape")
_FORMAT = (FIXED_SET, "the csv or json pattern")
_FILE = (FILE, "its content is parsed by the import; its file name is never stored or used")
# A driver upload's file name is text: it is stored (driver_packages.filename and
# storage_key) and used as a path. The walk sees one leaf per upload, so the upload is
# classified by its name's rule: `_validate_filename` refuses a NUL with a 422
# (INV-DRV-3). The content is the archive, stored as bytes.
_DRIVER_FILE = (
    OWN_RULE,
    "file name: driver_packages.filename and storage_key, _validate_filename refuses a "
    "NUL (INV-DRV-3); content: the stored archive",
)


def _text(column: str) -> tuple[str, str]:
    return (TEXT_COLUMN, column)


CLASSIFICATION = {
    **{
        f"{model}.{field}": _text(f"device_templates.{field}")
        for model in ("TemplateCreate", "TemplateUpdate")
        for field in ("name", "vendor", "model", "part_number", "description", "icon")
    },
    **{
        f"{model}.{field}": _text(f"hypervisors.{field}")
        for model in ("HypervisorCreate", "HypervisorUpdate")
        for field in ("name", "hypervisor_type", "endpoint", "description")
    },
    **{
        f"{model}.{field}": _text(f"device_groups.{field}")
        for model in ("DeviceGroupCreate", "DeviceGroupUpdate")
        for field in ("name", "description")
    },
    "DeviceCreate.name": _text("devices.name"),
    "DeviceUpdate.name": _text("devices.name"),
    "InternalDeviceCreate.name": _text("devices.name"),
    "PortCreate.name": _text("ports.name"),
    "PortUpdate.name": _text("ports.name"),
    "BulkPortCreate.name_prefix": _text("ports.name"),
    **{
        f"{model}.field_data{{{part}}}": _JSON
        for model in (
            "DeviceCreate",
            "DeviceUpdate",
            "InternalDeviceCreate",
            "PortCreate",
            "PortUpdate",
            "BulkPortCreate",
        )
        for part in ("key", "value")
    },
    "FieldDefinition.key": _JSON,
    "FieldDefinition.label": _JSON,
    "FieldDefinition.default": _JSON,
    "FieldDefinition.options[]": _JSON,
    "SectionDefinition.name": _JSON,
    "DeviceConfigVersionCreate.description": _text("device_config_versions.description"),
    **{
        f"DeviceConfigVersionCreate.config{{{part}}}": (
            THROUGH_A_DRIVER,
            "device_config_versions.config (json), and sent to the driver as a configure "
            "run's keyword arguments when the version is applied",
        )
        for part in ("key", "value")
    },
    "DeviceConfigRestoreRequest.description": _text("device_config_versions.description"),
    "DriverUpdate.name": _text("driver_packages.name"),
    "DriverUpdate.description": _text("driver_packages.description"),
    "DriverUpdate.connection_type": (FIXED_SET, "VALID_CONNECTION_TYPES"),
    "POST /drivers body name": _text("driver_packages.name"),
    "POST /drivers body description": _text("driver_packages.description"),
    "POST /drivers body connection_type": (FIXED_SET, "VALID_CONNECTION_TYPES"),
    "POST /drivers body file": _DRIVER_FILE,
    "PUT /drivers/{driver_id}/file body file": _DRIVER_FILE,
    "POST /devices/import body file": _FILE,
    "POST /templates/import body file": _FILE,
    "GET /devices/export query format": _FORMAT,
    "POST /devices/import query format": _FORMAT,
    "GET /templates/export query format": _FORMAT,
    "POST /templates/import query format": _FORMAT,
    "ResolveByNameRequest.names[]": _text("compared with devices.name"),
    "GET /devices query search": _text("matched against devices.name"),
    "GET /templates query template_type": _text("compared with device_templates.template_type"),
}


def test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul():
    fields = request_text_fields(app, refusers=[column_bounds._refuse_nul])
    assert classification_problems(fields, CLASSIFICATION) == []


ADMIN = {"sub": "00000000-0000-0000-0000-000000000001", "username": "admin", "role": "admin"}
INTERNAL = {"X-Internal-Token": "test-token"}
NUL_TEXT = ["\x00", "lab\x00", "\x00lab"]


@pytest.fixture
async def session_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def client(session_factory):
    async def _override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


def _nul_items(resp) -> list[tuple]:
    assert resp.status_code == 422, resp.text
    return [(e["type"], e["loc"], e["msg"]) for e in resp.json()["detail"]]


@pytest.mark.parametrize("text", NUL_TEXT)
@pytest.mark.parametrize("field", ["name", "description"])
async def test_a_driver_upload_with_a_nul_is_a_422_and_stores_nothing(
    client, session_factory, text, field
):
    form = {"name": "drv", "connection_type": "Hypervisor", field: text}
    resp = await client.post(
        "/drivers", data=form, files={"file": ("d.zip", io.BytesIO(b"PK"), "application/zip")}
    )
    assert _nul_items(resp) == [(NUL_TEXT_TYPE, ["body", field], NUL_TEXT_MESSAGE)]
    async with session_factory() as session:
        assert (await session.execute(select(DriverPackage))).scalars().all() == []


@pytest.mark.parametrize("text", NUL_TEXT)
@pytest.mark.parametrize(
    ("method", "path", "body", "loc"),
    [
        ("put", f"/drivers/{uuid.uuid4()}", lambda t: {"name": t}, ["body", "name"]),
        ("put", f"/drivers/{uuid.uuid4()}", lambda t: {"description": t}, ["body", "description"]),
        (
            "post",
            f"/devices/{uuid.uuid4()}/config-versions",
            lambda t: {"config": {}, "description": t},
            ["body", "description"],
        ),
        (
            "post",
            f"/devices/{uuid.uuid4()}/config-versions/{uuid.uuid4()}/restore",
            lambda t: {"description": t},
            ["body", "description"],
        ),
        ("post", "/devices/resolve-by-name", lambda t: {"names": ["sw1", t]}, ["body", "names", 1]),
    ],
    ids=[
        "driver-name",
        "driver-description",
        "config-version-description",
        "restore-description",
        "resolve-by-name",
    ],
)
async def test_a_write_or_lookup_with_a_nul_is_a_422_naming_it(
    client, text, method, path, body, loc
):
    resp = await getattr(client, method)(path, json=body(text), headers=INTERNAL)
    assert _nul_items(resp) == [(NUL_TEXT_TYPE, loc, NUL_TEXT_MESSAGE)]


@pytest.mark.parametrize("text", NUL_TEXT)
@pytest.mark.parametrize(
    ("path", "name"), [("/devices", "search"), ("/templates", "template_type")]
)
async def test_a_filter_holding_a_nul_is_a_422_naming_it(client, text, path, name):
    resp = await client.get(path, params={name: text})
    assert _nul_items(resp) == [(NUL_TEXT_TYPE, ["query", name], NUL_TEXT_MESSAGE)]


def _raw_multipart(filename: str) -> tuple[bytes, str]:
    """A driver upload whose file name is sent as written: httpx percent-encodes a NUL
    in a file name, so the body is built by hand."""
    boundary = "herd-nul-boundary"
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="name"\r\n\r\ndrv\r\n',
        f'--{boundary}\r\nContent-Disposition: form-data; name="connection_type"\r\n\r\n'
        "Hypervisor\r\n",
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"'
        "\r\nContent-Type: application/zip\r\n\r\n",
    ]
    body = "".join(parts).encode() + b"PK\x03\x04" + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


NUL_FILE_NAMES = ["d\x00.zip", "\x00.zip", "driver\x00x.tar.gz"]


@pytest.mark.parametrize("filename", NUL_FILE_NAMES)
@pytest.mark.parametrize(
    ("method", "path"),
    [("post", "/drivers"), ("put", f"/drivers/{uuid.uuid4()}/file")],
    ids=["upload", "replace-file"],
)
async def test_a_driver_file_name_holding_a_nul_is_a_422_and_stores_nothing(
    client, session_factory, filename, method, path
):
    body, content_type = _raw_multipart(filename)
    resp = await client.request(method, path, content=body, headers={"content-type": content_type})
    assert (resp.status_code, resp.json()) == (422, {"detail": FILENAME_NUL_DETAIL})
    assert FILENAME_NUL_DETAIL == "Invalid file name: a NUL character is not allowed"
    async with session_factory() as session:
        assert (await session.execute(select(DriverPackage))).scalars().all() == []


async def test_the_hand_built_upload_reaches_the_file_name_check_as_written(client):
    """The raw body is a real upload: the same body with a traversal name is refused
    by the neighboring rule of the same check (INV-DRV-3)."""
    body, content_type = _raw_multipart("a..b.zip")
    resp = await client.post("/drivers", content=body, headers={"content-type": content_type})
    assert (resp.status_code, resp.json()) == (
        422,
        {"detail": "Invalid file name: path separators and traversal segments are not allowed"},
    )


@pytest.mark.parametrize(
    "config",
    [
        {"commands": ["hostname a\x00b"]},
        {"hostname": "\x00"},
        {"interfaces": {"eth\x00": {"ip": "192.0.2.1/24"}}},
        {"bgp": [{"neighbors": [{"password": "x\x00"}]}]},
    ],
    ids=["list-string", "value", "nested-key", "deep-value"],
)
async def test_a_config_version_holding_a_nul_anywhere_is_a_422_and_stores_nothing(
    client, session_factory, config
):
    resp = await client.post(
        f"/devices/{uuid.uuid4()}/config-versions", json={"config": config}, headers=INTERNAL
    )
    assert _nul_items(resp) == [(NUL_TEXT_TYPE, ["body", "config"], NUL_TEXT_MESSAGE)]
    async with session_factory() as session:
        assert (await session.execute(select(DeviceConfigVersion))).scalars().all() == []
