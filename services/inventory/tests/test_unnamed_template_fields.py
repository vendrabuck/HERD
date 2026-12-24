"""Field values of a row whose template does not name its fields (INV-RED-6, INV-TPL-34).

The invariant: no answer to a caller who is not an admin or superadmin carries the
stored value of a field the row's template marks as a password, or any stored field
value of a row whose template cannot say which fields are passwords.

Inventory cannot learn a template's fields when its stored `sections` is null, empty, or
not sections of fields (`herd_common.field_masking.sections_name_their_fields`). No
request stores such a value (INV-TPL-4), so each test writes the row through the session.
`UNNAMED` enumerates the shapes, `_seed` one row of each template type, and
`READERS` the roles; `NON_ADMIN_READS` (test_field_data_untyped_keys.py) is every read a
non-admin may call that answers a stored `field_data`, and `test_the_reads_are_the_guards`
holds the requests made here to it.

The other direction is held beside it: a template that names its fields shows what is no
password, masks what is one, and is never answered withheld.
"""

import json
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device, DeviceStatus
from app.models.device_group import DeviceGroup, DeviceGroupDevice, DeviceGroupPermission
from app.models.driver_package import DriverPackage
from app.models.hypervisor import Hypervisor
from app.models.port import Port
from app.models.template import DeviceTemplate
from app.services import template_service
from app.services.field_redaction import REDACTED_VALUE, answerable_sections
from app.services.template_service import UNDEFINED_ROW_FIELDS_DETAIL_PREFIX
from herd_common.enums import TopologyType
from herd_common.json_depth import JSON_OBJECT_MAX_DEPTH
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.test_field_data_untyped_keys import NON_ADMIN_READS, _route_of

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
Session = async_sessionmaker(engine, expire_on_commit=False)

USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000cc")
USER_GROUP = uuid.uuid4()
GROUPS = "app.services.auth_groups.fetch_user_group_ids"
INTERNAL_TOKEN = "internal-test-token"
INTERNAL = {"X-Internal-Token": INTERNAL_TOKEN}

PASSWORD_FIELD = {"key": "admin_password", "label": "Admin password", "type": "password"}
HOST_FIELD = {"key": "host", "label": "Host", "type": "string"}
GOOD = {"name": "Access", "fields": [PASSWORD_FIELD, HOST_FIELD]}
UNNAMED = {
    "null": None,
    "empty": [],
    "text": "text",
    "object": {"fields": [HOST_FIELD]},
    "section no object": [5],
    "no fields": [{"name": "S"}],
    "fields null": [{"name": "S", "fields": None}],
    "fields an object": [{"name": "S", "fields": {"key": "host", "type": "string"}}],
    "field no object": [{"name": "S", "fields": ["host"]}],
    "field without a key": [{"name": "S", "fields": [{"type": "string"}]}],
    "field with an empty key": [{"name": "S", "fields": [{"key": "", "type": "string"}]}],
    "a good section beside a bad one": [GOOD, {"name": "T"}],
    "a good section beside one that is no object": [GOOD, "T"],
}
TEMPLATE_TYPES = ("device", "dynamic", "port")
STORED = {
    "admin_password": "stored-password",
    "host": "stored-host",
    "mgmt": ["stored-list"],
    "count": 7,
    "blank": "",
    "nothing": None,
}
READERS = ("superadmin", "admin", "user")


async def _override_get_db():
    async with Session() as session:
        yield session


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    app.dependency_overrides.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(autouse=True)
def internal_token(monkeypatch):
    monkeypatch.setattr("app.routers.devices.settings.internal_api_token", INTERNAL_TOKEN)
    monkeypatch.setattr(
        "app.services.device_visibility.settings.internal_api_token", INTERNAL_TOKEN
    )


@pytest.fixture(autouse=True)
def groups():
    with patch(GROUPS, new=AsyncMock(return_value=[USER_GROUP])):
        yield


def client_as(role: str, get_db_override=_override_get_db) -> AsyncClient:
    app.dependency_overrides[get_db] = get_db_override
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(USER_ID),
        "username": "u",
        "role": role,
    }
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer user-jwt"},
    )


async def seed_rows(session, sections, *, stored: dict = STORED, tag: str = "") -> dict:
    """One template of each type holding `sections`, a device on the device template, an
    instance device on the dynamic one, and a port on the port template (its device's
    template names its fields), each row holding `stored`, all visible to USER_GROUP."""
    ids = {
        key: uuid.uuid4()
        for key in ("drv", "recipe", "hv", "group", "named", "device", "dynamic", "port")
        + ("dev", "inst", "carrier", "eth0")
    }
    package = {
        "filename": "d.zip",
        "size_bytes": 1,
        "sha256": "0" * 64,
        "uploaded_by": "t",
    }

    def device(key: str, template: str, field_data: dict, **extra) -> Device:
        return Device(
            id=ids[key],
            name=f"{key}{tag}",
            template_id=ids[template],
            topology_type=TopologyType.PHYSICAL,
            status=DeviceStatus.AVAILABLE,
            field_data=field_data,
            **extra,
        )

    def template(key: str, template_type: str, value, **extra) -> DeviceTemplate:
        return DeviceTemplate(
            id=ids[key],
            name=f"tpl {key}{tag}",
            template_type=template_type,
            vendor="V",
            model="M",
            sections=value,
            **extra,
        )

    rows = [
        DriverPackage(
            id=ids["drv"],
            name=f"mgmt{tag}",
            connection_type="Management",
            storage_key=f"k{tag}",
            **package,
        ),
        DriverPackage(
            id=ids["recipe"],
            name=f"recipe{tag}",
            connection_type="Hypervisor",
            storage_key=f"r{tag}",
            **package,
        ),
        DeviceGroup(id=ids["group"], name=f"granted{tag}"),
        DeviceGroupPermission(device_group_id=ids["group"], user_group_id=USER_GROUP),
        Hypervisor(
            id=ids["hv"],
            name=f"hv{tag}",
            hypervisor_type="proxmox",
            endpoint="https://hv.test",
            secret_id=uuid.uuid4(),
            device_group_id=ids["group"],
        ),
        template("named", "device", [GOOD], driver_id=ids["drv"]),
        template("device", "device", sections, driver_id=ids["drv"]),
        template("dynamic", "dynamic", sections, driver_id=ids["recipe"], hypervisor_id=ids["hv"]),
        template("port", "port", sections),
        device("dev", "device", stored),
        device("inst", "dynamic", stored, request_id=uuid.uuid4()),
        device("carrier", "named", {"host": "carrier-host"}),
        Port(
            id=ids["eth0"],
            name="eth0",
            device_id=ids["carrier"],
            template_id=ids["port"],
            field_data=stored,
        ),
    ]
    rows += [
        DeviceGroupDevice(device_group_id=ids["group"], device_id=ids[key])
        for key in ("dev", "inst", "carrier")
    ]
    for row in rows:
        session.add(row)
        await session.flush()
    await session.commit()
    return ids


async def _seed(sections, **kwargs) -> dict:
    async with Session() as session:
        return await seed_rows(session, sections, **kwargs)


async def field_answers(
    ac: AsyncClient, ids: dict, driven: set | None = None, texts: list | None = None
) -> dict:
    """Every read that answers a stored `field_data`: (read, row) to (field_data,
    withheld). The non-admin list holds only Management devices, so not the instance."""
    out: dict = {}
    names = {str(ids[key]): key for key in ("dev", "inst", "carrier", "eth0")}

    async def ask(read: str, request, pick) -> None:
        resp = await request
        assert resp.status_code == 200, (read, resp.text)
        if driven is not None:
            driven.add(_route_of(resp.request))
        if texts is not None:
            texts.append(resp.text)
        for row in pick(resp.json()):
            if row["id"] in names:
                answer = (row["field_data"], row["field_data_withheld"])
                out[(read, names[row["id"]])] = answer

    await ask("list", ac.get("/devices", params={"limit": 500}), lambda b: b["items"])
    await ask("search", ac.get("/devices", params={"search": "dev"}), lambda b: b["items"])
    wanted = [str(ids[key]) for key in ("dev", "inst", "carrier")]
    await ask("batch", ac.post("/devices/batch", json={"device_ids": wanted}), lambda b: b["items"])
    for key in ("dev", "inst", "carrier"):
        await ask("single", ac.get(f"/devices/{ids[key]}"), lambda b: [b])
    await ask("ports", ac.get(f"/devices/{ids['carrier']}/ports"), lambda b: b)
    await ask("port", ac.get(f"/ports/{ids['eth0']}"), lambda b: [b])
    return out


UNNAMED_ROWS = {
    ("list", "dev"),
    ("search", "dev"),
    ("batch", "dev"),
    ("batch", "inst"),
    ("single", "dev"),
    ("single", "inst"),
    ("ports", "eth0"),
    ("port", "eth0"),
}
CARRIER_ROWS = {("list", "carrier"), ("batch", "carrier"), ("single", "carrier")}


@pytest.mark.asyncio
async def test_the_reads_are_the_guards():
    ids = await _seed(None)
    driven: set = set()
    async with client_as("user") as ac:
        await field_answers(ac, ids, driven)
    assert driven == NON_ADMIN_READS


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", list(UNNAMED))
async def test_a_user_is_answered_no_field_value_when_the_template_does_not_name_its_fields(shape):
    """INV-RED-6, on each template type and each read; the row beside it, whose template
    names its fields, is answered as usual."""
    ids = await _seed(UNNAMED[shape])
    texts: list[str] = []
    async with client_as("user") as ac:
        answers = await field_answers(ac, ids, texts=texts)
    expected = dict.fromkeys(UNNAMED_ROWS, ({}, True))
    expected |= dict.fromkeys(CARRIER_ROWS, ({"host": "carrier-host"}, False))
    assert answers == expected
    for text in texts:
        assert "stored-" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["admin", "superadmin"])
@pytest.mark.parametrize("shape", list(UNNAMED))
async def test_an_admin_reads_every_value_whatever_the_template_holds(shape, role):
    ids = await _seed(UNNAMED[shape])
    async with client_as(role) as ac:
        answers = await field_answers(ac, ids)
        for key in ("dev", "inst"):
            resp = await ac.get(f"/devices/{ids[key]}/internal", headers=INTERNAL)
            assert resp.status_code == 200, resp.text
            answers[("internal", key)] = (
                resp.json()["field_data"],
                resp.json()["field_data_withheld"],
            )
        exported = await ac.get("/devices/export", params={"format": "json"})
    assert exported.status_code == 200, exported.text
    # The device export leaves instance devices out, so it holds `dev` alone.
    records = {r["name"]: r["field_data"] for r in exported.json()["items"]}
    assert records == {"dev": STORED, "carrier": {"host": "carrier-host"}}
    rows = UNNAMED_ROWS | {("list", "inst"), ("internal", "dev"), ("internal", "inst")}
    expected = dict.fromkeys(rows, (STORED, False))
    expected |= dict.fromkeys(CARRIER_ROWS, ({"host": "carrier-host"}, False))
    assert answers == expected


@pytest.mark.asyncio
async def test_a_row_that_stores_no_value_is_not_answered_withheld():
    ids = await _seed(None, stored={})
    async with client_as("user") as ac:
        answers = await field_answers(ac, ids)
    assert all(answers[row] == ({}, False) for row in UNNAMED_ROWS)


@pytest.mark.asyncio
async def test_a_value_nested_too_deep_beside_an_unnamed_template_is_withheld_once():
    """Both causes on one row (INV-DEV-19, INV-RED-6): no value, one flag."""
    deep: dict = {}
    for _ in range(JSON_OBJECT_MAX_DEPTH + 5):
        deep = {"d": deep}
    for stored in ({"deep": deep}, {"deep": deep, "host": "stored-host"}):
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
        ids = await _seed(None, stored=stored)
        async with client_as("user") as ac:
            answers = await field_answers(ac, ids)
        assert all(answers[row] == ({}, True) for row in UNNAMED_ROWS)


@pytest.mark.asyncio
async def test_a_template_with_one_section_and_no_password_field_shows_its_values():
    ids = await _seed([{"name": "S", "fields": [HOST_FIELD]}], stored={"host": "h"})
    async with client_as("user") as ac:
        answers = await field_answers(ac, ids)
    assert all(answers[row] == ({"host": "h"}, False) for row in UNNAMED_ROWS)


@pytest.mark.asyncio
async def test_a_template_with_a_password_field_masks_that_field_in_any_case_and_no_other():
    """`Admin_Password` is the password field's key in another case (INV-TPL-32)."""
    stored = {"admin_password": "p", "Admin_Password": "q", "host": "h"}
    ids = await _seed([GOOD], stored=stored)
    async with client_as("user") as ac:
        answers = await field_answers(ac, ids)
    masked = {"admin_password": REDACTED_VALUE, "Admin_Password": REDACTED_VALUE, "host": "h"}
    assert all(answers[row] == (masked, False) for row in UNNAMED_ROWS)


# --- the template's own reads, and its repair (INV-TPL-34) ------------------------


def _answered_to_admin(sections) -> list:
    """The stored sections when the response can carry them, else none."""
    whole = isinstance(sections, list) and all(isinstance(s, dict) for s in sections)
    return sections if whole else []


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", list(UNNAMED))
async def test_every_role_opens_a_template_that_does_not_name_its_fields(shape):
    sections = UNNAMED[shape]
    assert answerable_sections(sections) == _answered_to_admin(sections)
    ids = await _seed(sections)
    for role in READERS:
        expected = [] if role == "user" else _answered_to_admin(sections)
        async with client_as(role) as ac:
            listed = await ac.get("/templates")
            assert listed.status_code == 200, (role, listed.text)
            by_id = {t["id"]: t["sections"] for t in listed.json()["items"]}
            assert len(by_id) == 4
            for key in TEMPLATE_TYPES:
                single = await ac.get(f"/templates/{ids[key]}")
                assert single.status_code == 200, (role, single.text)
                assert single.json()["sections"] == expected
                assert by_id[str(ids[key])] == expected
                internal = await ac.get(f"/templates/{ids[key]}/internal", headers=INTERNAL)
                assert internal.status_code == 200, internal.text
                assert internal.json()["sections"] == _answered_to_admin(sections)


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", list(UNNAMED))
async def test_an_admin_repairs_the_template_by_saving_its_sections(shape):
    """`PUT /templates/{id}` with sections, on each template type and with rows of the
    template present: afterwards a user is answered by the new sections."""
    ids = await _seed(UNNAMED[shape], stored={"admin_password": "p", "host": "h"})
    async with client_as("admin") as ac:
        for key in TEMPLATE_TYPES:
            saved = await ac.put(f"/templates/{ids[key]}", json={"sections": [GOOD]})
            assert saved.status_code == 200, saved.text
            assert len(saved.json()["sections"]) == 1
    async with client_as("user") as ac:
        answers = await field_answers(ac, ids)
    masked = {"admin_password": REDACTED_VALUE, "host": "h"}
    assert all(answers[row] == (masked, False) for row in UNNAMED_ROWS)


@pytest.mark.asyncio
async def test_a_template_edit_without_sections_leaves_the_rows_withheld():
    ids = await _seed(None)
    async with client_as("admin") as ac:
        for key in TEMPLATE_TYPES:
            saved = await ac.put(f"/templates/{ids[key]}", json={"description": "rack 4"})
            assert saved.status_code == 200, saved.text
            assert saved.json()["sections"] == []
    async with client_as("user") as ac:
        answers = await field_answers(ac, ids)
    assert all(answers[row] == ({}, True) for row in UNNAMED_ROWS)


@pytest.mark.asyncio
async def test_a_template_import_repairs_it_too():
    ids = await _seed(None, stored={"admin_password": "p", "host": "h"})
    row = {"name": "tpl device", "template_type": "device", "sections": [GOOD]}
    async with client_as("admin") as ac:
        resp = await ac.post(
            "/templates/import",
            params={"dry_run": "false"},
            files={"file": ("t.json", json.dumps([row]).encode(), "application/json")},
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["updated"] == 1, resp.text
    async with client_as("user") as ac:
        answers = await field_answers(ac, ids)
    masked = {"admin_password": REDACTED_VALUE, "host": "h"}
    assert answers[("single", "dev")] == (masked, False)


# --- the fields a repair must define (INV-TPL-35) ---------------------------------

MISSING = (
    "The devices and ports of this template store fields that the new sections do not "
    "define; define each one, with the type password for a password, then save the "
    "template again. Missing: "
)
# Every key of STORED that holds a value: `blank` and `nothing` hold none.
VALUED = ("admin_password", "count", "host", "mgmt")


def fields_named(*keys: str) -> list[dict]:
    """Sections that define `keys`, the password field typed as one."""
    fields = [
        {"key": key, "label": key, "type": "password" if "password" in key else "string"}
        for key in keys
    ]
    return [{"name": "S", "fields": fields}]


async def _template_row(template_id: uuid.UUID) -> tuple:
    async with Session() as session:
        found = await session.execute(
            select(DeviceTemplate.sections, DeviceTemplate.name, DeviceTemplate.modified_by).where(
                DeviceTemplate.id == template_id
            )
        )
        return tuple(found.one())


async def _set_field_data(model, row_id: uuid.UUID, field_data) -> None:
    async with Session() as session:
        (await session.get(model, row_id)).field_data = field_data
        await session.commit()


async def _save(ac: AsyncClient, template_id: uuid.UUID, sections: list[dict]) -> tuple:
    resp = await ac.put(f"/templates/{template_id}", json={"sections": sections})
    return resp.status_code, resp.json().get("detail")


def test_the_missing_fields_text_is_the_one_the_service_raises():
    assert UNDEFINED_ROW_FIELDS_DETAIL_PREFIX == MISSING


@pytest.mark.asyncio
@pytest.mark.parametrize("template_type", TEMPLATE_TYPES)
@pytest.mark.parametrize("shape", list(UNNAMED))
async def test_a_save_must_define_every_field_the_templates_rows_store(shape, template_type):
    """Each stored key left out in turn, and all of them: 409 naming the keys and no
    value, with nothing changed. Then every key defined: saved."""
    sections = UNNAMED[shape]
    ids = await _seed(sections)
    template_id = ids[template_type]
    before = await _template_row(template_id)
    async with client_as("admin") as ac:
        for left_out in VALUED:
            if (
                left_out == "admin_password"
                and template_type == "dynamic"
                and GOOD in (sections if isinstance(sections, list) else [])
            ):
                continue  # INV-TPL-31 answers first: the next test
            new = fields_named(*(key for key in VALUED if key != left_out))
            body = {"sections": new, "name": "renamed"}
            resp = await ac.put(f"/templates/{template_id}", json=body)
            assert (resp.status_code, resp.json()) == (409, {"detail": MISSING + left_out})
        new = fields_named("admin_password", "unrelated")
        assert await _save(ac, template_id, new) == (409, MISSING + "count, host, mgmt")
        assert await _template_row(template_id) == before
        assert await _save(ac, template_id, fields_named(*VALUED)) == (200, None)


@pytest.mark.asyncio
async def test_a_stored_password_field_left_out_beside_an_instance_answers_the_password_refusal():
    """INV-TPL-31 is judged before the missing fields (INV-TPL-35)."""
    ids = await _seed(UNNAMED["a good section beside a bad one"])
    async with client_as("admin") as ac:
        answer = await _save(ac, ids["dynamic"], fields_named("host"))
    assert answer == (409, template_service.PASSWORD_FIELD_IN_USE_DETAIL)


@pytest.mark.asyncio
@pytest.mark.parametrize("template_type", TEMPLATE_TYPES)
async def test_a_stored_key_is_defined_by_its_spelling_in_another_case(template_type):
    ids = await _seed(None)
    new = fields_named("ADMIN_password", "Count", "HOST", "mgmt")
    async with client_as("admin") as ac:
        assert await _save(ac, ids[template_type], new) == (200, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "counts"),
    [
        (None, False),
        ("", False),
        ([], False),
        ({}, False),
        (0, True),
        (False, True),
        (" ", True),
        ({"inner_key": "stored-inner"}, True),
        ([None], True),
    ],
    ids=str,
)
@pytest.mark.parametrize("template_type", TEMPLATE_TYPES)
async def test_a_key_counts_when_a_row_stores_a_value_under_it(template_type, value, counts):
    """Null and an empty text, list, or object are no value; a nested object counts as
    its own key, never as a key inside it."""
    ids = await _seed(None, stored={"outer": value})
    async with client_as("admin") as ac:
        answer = await _save(ac, ids[template_type], fields_named("another"))
    assert answer == ((409, MISSING + "outer") if counts else (200, None))


@pytest.mark.asyncio
async def test_the_keys_of_every_row_of_the_template_count_and_no_other_templates():
    """Two devices of one template with different keys, one key empty on the first and
    set on the second, one the other way round, and a third device whose `field_data` is
    no object."""
    ids = await _seed(None, stored={"first": "a", "both": "", "early": "e"})
    async with Session() as session:
        for name, stored in (
            ("three", ["first"]),
            ("two", {"second": "b", "both": "c", "early": ""}),
        ):
            session.add(
                Device(
                    name=name,
                    template_id=ids["device"],
                    topology_type=TopologyType.PHYSICAL,
                    status=DeviceStatus.AVAILABLE,
                    field_data=stored,
                )
            )
        await session.commit()
    async with client_as("admin") as ac:
        new = fields_named("another")
        assert await _save(ac, ids["device"], new) == (409, MISSING + "both, early, first, second")
        assert await _save(ac, ids["dynamic"], new) == (409, MISSING + "early, first")
        assert await _save(ac, ids["port"], new) == (409, MISSING + "early, first")
        new = fields_named("both", "early", "first", "second")
        assert await _save(ac, ids["device"], new) == (200, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("template_type", TEMPLATE_TYPES)
async def test_a_template_with_no_row_is_saved_with_any_sections(template_type):
    ids = await _seed(None)
    async with Session() as session:
        for model, key in ((Port, "eth0"), (Device, "dev"), (Device, "inst")):
            await session.delete(await session.get(model, ids[key]))
        await session.commit()
    async with client_as("admin") as ac:
        assert await _save(ac, ids[template_type], fields_named("another")) == (200, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("template_type", "stored"),
    [
        ("device", {"device_id": "a"}),
        ("device", {"device_id": ""}),
        ("dynamic", {"request_id": "a", "secret_token": "b"}),
        ("device", {"ip": "a", "IP": "b"}),
        ("dynamic", {"ip": "a", "IP": "b"}),
        ("port", {"ip": "a", "IP": "b"}),
        ("device", {"ip\n": "a"}),
    ],
    ids=str,
)
async def test_a_save_that_lists_every_stored_key_is_accepted(template_type, stored):
    """A key the rows store is not an added key: one the driver's context reserves or
    one ending in a newline (INV-TPL-5) and a pair that differs only in case
    (INV-TPL-32) can be defined. The same key is refused where no row stores it."""
    ids = await _seed(None, stored=stored)
    async with client_as("admin") as ac:
        assert await _save(ac, ids[template_type], fields_named(*stored)) == (200, None)
        if template_type != "port":
            for model, key in ((Device, "dev"), (Device, "inst")):
                await _set_field_data(model, ids[key], {})
            other = {"device": "dynamic", "dynamic": "device"}[template_type]
            if "secret_token" not in stored:
                assert (await _save(ac, ids[other], fields_named(*stored)))[0] == 422


@pytest.mark.asyncio
async def test_a_missing_key_that_ends_in_a_newline_is_named_quoted():
    ids = await _seed(None, stored={"ip\n": "a", "host": "b"})
    async with client_as("admin") as ac:
        answer = await _save(ac, ids["device"], fields_named("another"))
    assert answer == (409, MISSING + "host, 'ip\\n'")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key", ["mgmt-ip", "ssh.port", "a b", "", "h\u00f6st", "\ud800"], ids=ascii
)
async def test_a_key_no_template_can_define_is_not_asked_for(key):
    """A recipe may return such a key (INV-DYN-3); no field key holds these characters."""
    ids = await _seed(None, stored={key: "stored-value", "host": "b"})
    async with client_as("admin") as ac:
        assert await _save(ac, ids["dynamic"], fields_named("another")) == (409, MISSING + "host")
        assert await _save(ac, ids["dynamic"], fields_named("host")) == (200, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", ["true", "false"])
@pytest.mark.parametrize("template_type", TEMPLATE_TYPES)
async def test_a_template_import_row_that_leaves_a_stored_field_out_is_rejected(
    template_type, dry_run
):
    ids = await _seed(None)
    before = await _template_row(ids[template_type])

    async def imported(sections) -> dict:
        row = {"name": f"tpl {template_type}", "template_type": template_type}
        row["sections"] = sections
        resp = await ac.post(
            "/templates/import",
            params={"dry_run": dry_run},
            files={"file": ("t.json", json.dumps([row]).encode(), "application/json")},
        )
        assert resp.status_code == 200, resp.text
        [answer] = resp.json()["rows"]
        return answer

    async with client_as("admin") as ac:
        refused = await imported(fields_named("host", "mgmt"))
        assert refused["action"] == "reject"
        assert refused["reason"] == MISSING + "admin_password, count"
        assert await _template_row(ids[template_type]) == before
        assert (await imported(fields_named(*VALUED)))["action"] == "update"


@pytest.mark.asyncio
@pytest.mark.parametrize("template_type", TEMPLATE_TYPES)
async def test_an_edit_of_a_template_that_names_its_fields_never_reads_its_rows(template_type):
    """Its rows store keys that neither the old nor the new sections define."""
    ids = await _seed([GOOD])
    read = AsyncMock(side_effect=AssertionError("the rows were read"))
    with patch.object(template_service, "_row_field_keys", new=read):
        async with client_as("admin") as ac:
            for new in (fields_named("admin_password"), fields_named("admin_password", "extra")):
                assert await _save(ac, ids[template_type], new) == (200, None)
            reserved = fields_named("admin_password", "device_id")
            status = (await _save(ac, ids[template_type], reserved))[0]
            assert status == (200 if template_type == "port" else 422)
    read.assert_not_called()


@pytest.mark.asyncio
async def test_an_update_without_sections_never_reads_the_rows():
    ids = await _seed(None)
    read = AsyncMock(side_effect=AssertionError("the rows were read"))
    with patch.object(template_service, "_row_field_keys", new=read):
        async with client_as("admin") as ac:
            for key in TEMPLATE_TYPES:
                saved = await ac.put(f"/templates/{ids[key]}", json={"description": "rack 4"})
                assert saved.status_code == 200, saved.text


# --- writes beside withheld values -------------------------------------------------


async def _stored_values(ids: dict) -> dict:
    async with client_as("admin") as ac:
        answers = await field_answers(ac, ids)
    return {row: answers[row] for row in UNNAMED_ROWS}


@pytest.mark.asyncio
async def test_a_user_cannot_write_over_values_that_were_withheld():
    """Sending the answer back is refused, on a device and on a port, and the admin then
    reads every stored value."""
    ids = await _seed(None)
    before = await _stored_values(ids)
    async with client_as("user") as ac:
        for path in (f"/devices/{ids['dev']}", f"/devices/{ids['inst']}", f"/ports/{ids['eth0']}"):
            answer = (await ac.get(path)).json()
            for body in ({"field_data": answer["field_data"]}, {"name": "renamed"}):
                assert (await ac.put(path, json=body)).status_code == 403
    assert await _stored_values(ids) == before == dict.fromkeys(UNNAMED_ROWS, (STORED, False))


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["null", "empty", "a good section beside a bad one"])
async def test_an_admin_saves_a_row_of_such_a_template(shape):
    """The template defines no field for a write: the stored values sent back are kept,
    another key is refused, and a device's rename keeps the values."""
    ids = await _seed(UNNAMED[shape])
    async with client_as("admin") as ac:
        for path in (f"/devices/{ids['dev']}", f"/ports/{ids['eth0']}"):
            if path.startswith("/devices"):  # a port's rename asks cabling first
                named = await ac.put(path, json={"name": "renamed"})
                assert named.status_code == 200, named.text
                assert named.json()["field_data"] == STORED
            kept = await ac.put(path, json={"field_data": STORED})
            assert (kept.status_code, kept.json()["field_data"]) == (200, STORED)
            refused = await ac.put(path, json={"field_data": {**STORED, "added": 1}})
            assert refused.status_code == 422
            assert refused.json()["detail"] == "Unknown fields: added"


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["null", "empty", "fields null"])
async def test_an_instance_created_on_such_a_template_is_answered_withheld_to_a_user(shape):
    ids = await _seed(UNNAMED[shape])
    returned = {"mgmt": "stored-address", "admin_password": "stored-password"}
    async with client_as("user") as ac:
        created = await ac.post(
            "/devices/internal",
            headers=INTERNAL,
            json={
                "template_id": str(ids["dynamic"]),
                "reservation_id": str(uuid.uuid4()),
                "field_data": returned,
            },
        )
        assert created.status_code == 201, created.text
        assert created.json()["field_data"] == returned
        async with Session() as session:
            session.add(
                DeviceGroupDevice(
                    device_group_id=ids["group"], device_id=uuid.UUID(created.json()["id"])
                )
            )
            await session.commit()
        answer = (await ac.get(f"/devices/{created.json()['id']}")).json()
    assert (answer["field_data"], answer["field_data_withheld"]) == ({}, True)
