"""Every request string inventory takes is classified, and each one bound for a text
column refuses a NUL character (issue #1764, INV-COL-6).

PostgreSQL refuses a NUL in a bound text value (SQLSTATE 22021), in a write or in a
WHERE clause; SQLite takes one, so these unit tests pin the refusal at the request.
The shared `herd_common.column_text` refusal guards every one of them, the fields of
section 8.17 through `app/schemas/column_bounds.py` (`ColumnText`, `column_string`,
INV-COL-2) as well as the rest (INV-COL-6), so each answers the same item (#1805).
`CLASSIFICATION` is the space: the walk over the app's routes (`request_text_fields`)
must find exactly these leaves, and each leaf classified as bound for a text or jsonb
column must carry that refusal; the walk counts only the shared refusal, so a field
guarded by a copy of the rule with its own wording fails it.
"""

import io
import typing
import uuid

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device
from app.models.device_config_version import DeviceConfigVersion
from app.models.device_group import DeviceGroup
from app.models.driver_package import VALID_CONNECTION_TYPES, DriverPackage
from app.models.hypervisor import Hypervisor
from app.models.port import Port
from app.models.template import DeviceTemplate
from app.services.driver_service import FILENAME_NUL_DETAIL
from app.storage import FILE_NAME_MAX_BYTES
from herd_common.column_text import (
    COMPARED_WITH_TEXT,
    FILE,
    FIXED_SET,
    JSON_COLUMN,
    OWN_RULE,
    THROUGH_A_DRIVER,
    classification_problems,
    column_coverage_problems,
    column_length,
    nul_text_refusal,
    request_text_fields,
    written_to,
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
_DRIVER_FILE = written_to(
    DriverPackage.filename,
    kind=OWN_RULE,
    # The router refuses a file name of more UTF-8 bytes, so of more characters too.
    held_to=FILE_NAME_MAX_BYTES,
    note=(
        "the file name, and as the last part of storage_key; _validate_filename refuses "
        "a NUL (INV-DRV-3), and _bounded_filename one longer than its column in "
        "characters or than the object store's file name in bytes (INV-DRV-25); "
        "content: the stored archive"
    ),
)
_CONNECTION_TYPE = written_to(
    DriverPackage.connection_type,
    kind=FIXED_SET,
    held_to=max(map(len, VALID_CONNECTION_TYPES)),
    note="VALID_CONNECTION_TYPES",
)


CLASSIFICATION = {
    **{
        f"{model}.{field}": written_to(DeviceTemplate.__table__.c[field])
        for model in ("TemplateCreate", "TemplateUpdate")
        for field in ("name", "vendor", "model", "part_number", "description", "icon")
    },
    **{
        f"{model}.{field}": written_to(Hypervisor.__table__.c[field])
        for model in ("HypervisorCreate", "HypervisorUpdate")
        for field in ("name", "hypervisor_type", "endpoint", "description")
    },
    **{
        f"{model}.{field}": written_to(DeviceGroup.__table__.c[field])
        for model in ("DeviceGroupCreate", "DeviceGroupUpdate")
        for field in ("name", "description")
    },
    "DeviceCreate.name": written_to(Device.name),
    "DeviceUpdate.name": written_to(Device.name),
    "InternalDeviceCreate.name": written_to(Device.name),
    "InternalDevicePort.name": written_to(Port.name),
    "PortCreate.name": written_to(Port.name),
    "PortUpdate.name": written_to(Port.name),
    "BulkPortCreate.name_prefix": written_to(
        Port.name, note="with the index appended, held to 200 characters (INV-PORT-5)"
    ),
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
    "DeviceConfigVersionCreate.description": written_to(DeviceConfigVersion.description),
    **{
        f"DeviceConfigVersionCreate.config{{{part}}}": (
            THROUGH_A_DRIVER,
            "device_config_versions.config (json), and sent to the driver as a configure "
            "run's keyword arguments when the version is applied",
        )
        for part in ("key", "value")
    },
    "DeviceConfigRestoreRequest.description": written_to(DeviceConfigVersion.description),
    "DriverUpdate.name": written_to(DriverPackage.name),
    "DriverUpdate.description": written_to(DriverPackage.description),
    "DriverUpdate.connection_type": _CONNECTION_TYPE,
    "POST /drivers body name": written_to(DriverPackage.name),
    "POST /drivers body description": written_to(DriverPackage.description),
    "POST /drivers body connection_type": _CONNECTION_TYPE,
    "POST /drivers body file": _DRIVER_FILE,
    "PUT /drivers/{driver_id}/file body file": _DRIVER_FILE,
    "POST /devices/import body file": _FILE,
    "POST /templates/import body file": _FILE,
    "POST /import/rehearsal body file": _FILE,
    "GET /devices/export query format": _FORMAT,
    "POST /devices/import query format": _FORMAT,
    "GET /templates/export query format": _FORMAT,
    "POST /templates/import query format": _FORMAT,
    "ResolveByNameRequest.names[]": (COMPARED_WITH_TEXT, "devices.name"),
    "GET /devices query search": (COMPARED_WITH_TEXT, "matched against devices.name"),
    "GET /templates query template_type": (
        COMPARED_WITH_TEXT,
        "device_templates.template_type",
    ),
}


# The `String(n)` columns no leaf of the walk names, each with the reason (issue
# #1803). This is inventory's one exemption table; `test_column_bounds.py` keeps none.
_FROM_TOKEN = "the caller's username from the token, which auth holds to varchar(100)"
COLUMN_EXEMPTIONS = {
    "devices.created_by_name": _FROM_TOKEN,
    "devices.modified_by_name": _FROM_TOKEN,
    "device_config_versions.author_name": _FROM_TOKEN,
    "device_config_apply_jobs.author_name": _FROM_TOKEN,
    "driver_packages.uploaded_by": _FROM_TOKEN,
    "device_config_apply_jobs.status": "a job status the service sets",
    "device_config_versions.connection_type": (
        "the device's driver's connection type, one of VALID_CONNECTION_TYPES"
    ),
    "device_templates.template_type": (
        "written from TemplateCreate.template_type, a Literal, which the walk records no "
        "leaf for: test_the_template_type_literal_fits_its_column holds its members"
    ),
    "driver_packages.sha256": "the archive's SHA-256 the service computes, 64 hex digits",
    "driver_packages.storage_key": (
        "the key the service builds from the file name, at most 70 characters longer "
        "(test_the_file_name_bound_leaves_room_for_the_storage_key)"
    ),
    # Issue #1945: the outbox row of a config version's activity event.
    "outbox.subject": "a NATS subject the service names in its own code",
}


def test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul():
    fields = request_text_fields(app)
    assert classification_problems(fields, CLASSIFICATION) == []


def test_every_string_column_is_written_by_a_classified_leaf_or_exempt():
    assert column_coverage_problems(Base.metadata, CLASSIFICATION, COLUMN_EXEMPTIONS) == []


def test_the_template_type_literal_fits_its_column():
    from app.schemas.template import TemplateCreate

    members = typing.get_args(TemplateCreate.model_fields["template_type"].annotation)
    assert members and max(map(len, members)) <= column_length(DeviceTemplate.template_type)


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


@pytest.mark.parametrize("text", NUL_TEXT)
@pytest.mark.parametrize("field", ["name", "description"])
async def test_a_driver_upload_with_a_nul_is_a_422_and_stores_nothing(
    client, session_factory, text, field
):
    form = {"name": "drv", "connection_type": "Hypervisor", field: text}
    resp = await client.post(
        "/drivers", data=form, files={"file": ("d.zip", io.BytesIO(b"PK"), "application/zip")}
    )
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("body", field))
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
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal(*loc))


@pytest.mark.parametrize("text", NUL_TEXT)
@pytest.mark.parametrize(
    ("path", "name"), [("/devices", "search"), ("/templates", "template_type")]
)
async def test_a_filter_holding_a_nul_is_a_422_naming_it(client, text, path, name):
    resp = await client.get(path, params={name: text})
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("query", name))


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
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("body", "config"))
    async with session_factory() as session:
        assert (await session.execute(select(DeviceConfigVersion))).scalars().all() == []


# A driver's name and file name are bounded by their columns (issue #1803) ------------


def _too_long(*loc, length: int) -> dict:
    return {
        "detail": [
            {
                "type": "string_too_long",
                "loc": list(loc),
                "msg": f"String should have at most {length} characters",
            }
        ]
    }


@pytest.fixture
def storage(monkeypatch):
    """The object store the driver routes write to, recorded instead of touched."""
    from app.services import driver_service

    calls: list[tuple] = []
    monkeypatch.setattr(driver_service, "upload_object", lambda *a: calls.append(("up", *a)))
    monkeypatch.setattr(driver_service, "delete_object", lambda *a: calls.append(("del", *a)))
    return calls


def _zip_named(length: int) -> str:
    return "d" * (length - len(".zip")) + ".zip"


def test_a_driver_update_name_at_its_column_length_passes_and_one_more_is_refused():
    from app.schemas.driver_package import DriverUpdate
    from pydantic import ValidationError

    length = column_length(DriverPackage.name)
    assert DriverUpdate(name="\U0001d11e" * length).name == "\U0001d11e" * length
    with pytest.raises(ValidationError) as exc:
        DriverUpdate(name="x" * (length + 1))
    assert exc.value.errors(include_url=False, include_input=False, include_context=False) == [
        {
            "type": "string_too_long",
            "loc": ("name",),
            "msg": f"String should have at most {length} characters",
        }
    ]


async def test_a_driver_upload_whose_name_is_one_past_its_column_is_a_422_and_stores_nothing(
    client, session_factory, storage
):
    length = column_length(DriverPackage.name)
    form = {"name": "n" * (length + 1), "connection_type": "Hypervisor"}
    resp = await client.post(
        "/drivers", data=form, files={"file": ("d.zip", io.BytesIO(b"PK"), "application/zip")}
    )
    assert (resp.status_code, resp.json()) == (422, _too_long("body", "name", length=length))
    assert storage == []
    async with session_factory() as session:
        assert (await session.execute(select(DriverPackage))).scalars().all() == []


async def test_a_driver_rename_one_past_its_column_is_a_422(client):
    length = column_length(DriverPackage.name)
    resp = await client.put(f"/drivers/{uuid.uuid4()}", json={"name": "n" * (length + 1)})
    assert (resp.status_code, resp.json()) == (422, _too_long("body", "name", length=length))


@pytest.mark.parametrize(
    ("method", "path"),
    [("post", "/drivers"), ("put", f"/drivers/{uuid.uuid4()}/file")],
    ids=["upload", "replace-file"],
)
async def test_a_driver_file_name_one_past_its_column_is_a_422_and_stores_nothing(
    client, session_factory, storage, method, path
):
    from app.routers.drivers import FILENAME_TOO_LONG_DETAIL

    length = column_length(DriverPackage.filename)
    resp = await client.request(
        method,
        path,
        data={"name": "drv", "connection_type": "Hypervisor"},
        files={"file": (_zip_named(length + 1), io.BytesIO(b"PK"), "application/zip")},
    )
    assert (resp.status_code, resp.json()) == (422, {"detail": FILENAME_TOO_LONG_DETAIL})
    assert FILENAME_TOO_LONG_DETAIL == f"Invalid file name: at most {length} characters"
    assert storage == []
    async with session_factory() as session:
        assert (await session.execute(select(DriverPackage))).scalars().all() == []


@pytest.fixture
def local_store(tmp_path):
    """The real local object store, in a temporary directory."""
    from app import storage as store

    store._backend, store._local_path = "local", tmp_path
    yield tmp_path
    store._backend, store._local_path = "none", None


def _stored_files(root) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


async def test_a_driver_whose_name_is_at_its_column_length_is_stored_and_replaced(
    client, session_factory, local_store
):
    """The name at its column's width in four-byte characters, and a file name at the
    most bytes the store holds (INV-DRV-25), through upload and file replace on the
    real local store."""
    from app.storage import FILE_NAME_MAX_BYTES

    name = "\U0001d11e" * column_length(DriverPackage.name)
    filename = _zip_named(FILE_NAME_MAX_BYTES)
    created = await client.post(
        "/drivers",
        data={"name": name, "connection_type": "Hypervisor"},
        files={"file": (filename, io.BytesIO(b"PK\x03\x04"), "application/zip")},
    )
    assert created.status_code == 201, created.text
    replaced = await client.put(
        f"/drivers/{created.json()['id']}/file",
        files={"file": (filename, io.BytesIO(b"PK\x03\x04x"), "application/zip")},
    )
    assert replaced.status_code == 200, replaced.text
    async with session_factory() as session:
        stored = (await session.execute(select(DriverPackage))).scalars().one()
    assert (stored.name, stored.filename) == (name, filename)
    assert _stored_files(local_store) == [stored.storage_key]
    assert (local_store / stored.storage_key).read_bytes() == b"PK\x03\x04x"


def test_the_file_name_bound_leaves_room_for_the_storage_key():
    """storage_key is `<driver id>/<file name>` after an upload and `<driver id>/<32
    hex>/<file name>` after a file replace (issue #1811): a file name at its column's
    width keeps either key within the key's own column."""
    from app.services.driver_service import replacement_storage_key

    driver_id = uuid.uuid4()
    filename = "f" * column_length(DriverPackage.filename)
    longest = replacement_storage_key(driver_id, filename)
    assert longest.endswith(f"/{filename}") and len(longest) > len(f"{driver_id}/{filename}")
    assert len(longest) <= column_length(DriverPackage.storage_key)
