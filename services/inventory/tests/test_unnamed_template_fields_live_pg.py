"""Postgres-live proof of the answers for a row whose template does not name its fields
(INV-RED-6, INV-TPL-34).

`device_templates.sections` is a `json` column that refuses an SQL NULL and takes a JSON
null, an empty array, or any other value, and no request stores one of those (INV-TPL-4).
So each test stores the value with an UPDATE of its own, as the column holds it, and reads
it back through the real routes on a real Postgres:

- a user who can see the rows is answered no field value of a device, of an instance
  device, or of a port by any read, each marked withheld, while an admin, a superadmin,
  and the internal device read are answered every value;
- each role opens the template and the template list, and so does the internal read;
- an admin's `PUT /templates/{id}` with sections, which for a dynamic template first
  takes the row `FOR UPDATE`, replaces the stored value while rows of the template exist,
  and the user is then answered by the new sections;
- such a save, and a template import row, is refused with 409 while the new sections
  leave out a field the template's rows store, naming the keys (INV-TPL-35);
- a template that names its fields is answered by its fields.

`test_unnamed_template_fields.py` holds every shape and the requests; this file stores the
shapes the column's own type decides.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). Used-ledger scoping (docs/specs/TESTING.md, issue #819): every
row this suite writes carries a random tag in its name, a port of its own device aside; a
foreign set of the same rows, its templates holding a JSON null too, is seeded under
another tag; every template, device, and port not of the test is snapshotted before and
after each test and must be unchanged; the test's own and its seeded rows are deleted in
a finally each.
"""

from __future__ import annotations

import json
import uuid
from unittest.mock import AsyncMock, patch

import jwt
import pytest
from app.config import settings
from app.database import get_db
from app.main import app
from app.models.device import Device
from app.models.device_group import DeviceGroup, DeviceGroupDevice, DeviceGroupPermission
from app.models.driver_package import DriverPackage
from app.models.hypervisor import Hypervisor
from app.models.port import Port
from app.models.template import DeviceTemplate
from app.services.field_redaction import REDACTED_VALUE
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.test_unnamed_template_fields import (
    CARRIER_ROWS,
    GOOD,
    GROUPS,
    INTERNAL,
    INTERNAL_TOKEN,
    MISSING,
    READERS,
    STORED,
    TEMPLATE_TYPES,
    UNNAMED_ROWS,
    USER_GROUP,
    USER_ID,
    VALUED,
    client_as,
    field_answers,
    fields_named,
    seed_rows,
)

_PG = pg_live_target()
PG_DSN = _PG.dsn

# The unit-suite conftest sets DB_SCHEMA="", so the mapped tables carry no schema;
# the live database keeps them under "inventory".
_CONNECT_ARGS = {"server_settings": {"search_path": "inventory"}}

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

# The JSON text stored, and what an admin's template read answers for it.
RAW = {
    "null": ("null", []),
    "empty": ("[]", []),
    "section no object": ('["x"]', []),
    "fields null": ('[{"name": "S", "fields": null}]', [{"name": "S", "fields": None}]),
}


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture(autouse=True)
def _callers(monkeypatch):
    monkeypatch.setattr("app.routers.devices.settings.internal_api_token", INTERNAL_TOKEN)
    monkeypatch.setattr(
        "app.services.device_visibility.settings.internal_api_token", INTERNAL_TOKEN
    )
    with patch(GROUPS, new=AsyncMock(return_value=[USER_GROUP])):
        yield
    app.dependency_overrides.clear()


@pytest.fixture
async def session_factory():
    engine = create_async_engine(PG_DSN, connect_args=_CONNECT_ARGS)
    await assert_connected_schema(engine, "inventory")
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _store(session_factory, ids: dict, raw: str) -> None:
    async with session_factory() as s:
        for key in TEMPLATE_TYPES:
            done = await s.execute(
                text("UPDATE device_templates SET sections = CAST(:raw AS json) WHERE id = :id"),
                {"raw": raw, "id": ids[key]},
            )
            assert done.rowcount == 1
        await s.commit()


async def _stored_text(session_factory, template_id: uuid.UUID) -> str:
    async with session_factory() as s:
        found = await s.execute(
            text("SELECT sections::text FROM device_templates WHERE id = :id"), {"id": template_id}
        )
        return found.scalar_one()


async def _foreign_snapshot(session_factory, own_ids: set) -> dict:
    async with session_factory() as s:
        out = {}
        for model, column in (
            (DeviceTemplate, DeviceTemplate.sections),
            (Device, Device.field_data),
            (Port, Port.field_data),
        ):
            rows = await s.execute(select(model.id, model.name, column, model.updated_at))
            out[model.__name__] = {r[0]: tuple(r[1:]) for r in rows if r[0] not in own_ids}
        return out


async def _delete_seeded(session_factory, ids: dict) -> None:
    every = list(ids.values())
    async with session_factory() as s:
        await s.execute(delete(Port).where(Port.id.in_(every)))
        await s.execute(delete(DeviceGroupDevice).where(DeviceGroupDevice.device_id.in_(every)))
        await s.execute(delete(Device).where(Device.id.in_(every)))
        await s.execute(delete(DeviceTemplate).where(DeviceTemplate.id.in_(every)))
        await s.execute(delete(Hypervisor).where(Hypervisor.id.in_(every)))
        await s.execute(
            delete(DeviceGroupPermission).where(DeviceGroupPermission.device_group_id.in_(every))
        )
        await s.execute(delete(DeviceGroup).where(DeviceGroup.id.in_(every)))
        await s.execute(delete(DriverPackage).where(DriverPackage.id.in_(every)))
        await s.commit()


@pytest.fixture
async def ids(session_factory):
    async with session_factory() as s:
        foreign = await seed_rows(s, [GOOD], tag=f"-pg-live-{uuid.uuid4().hex[:10]}")
    try:
        await _store(session_factory, foreign, "null")
        async with session_factory() as s:
            own = await seed_rows(s, [GOOD], tag=f"-pg-live-{uuid.uuid4().hex[:10]}")
        try:
            before = await _foreign_snapshot(session_factory, set(own.values()))
            assert {foreign[key] for key in TEMPLATE_TYPES} <= set(before["DeviceTemplate"])
            yield own
            assert await _foreign_snapshot(session_factory, set(own.values())) == before
        finally:
            await _delete_seeded(session_factory, own)
    finally:
        await _delete_seeded(session_factory, foreign)


@pytest.fixture
def as_role(session_factory):
    async def override_get_db():
        async with session_factory() as session:
            yield session

    return lambda role: client_as(role, override_get_db)


_CARRIER = dict.fromkeys(CARRIER_ROWS, ({"host": "carrier-host"}, False))


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", list(RAW))
async def test_each_role_is_answered_by_the_rule(session_factory, ids, as_role, shape):
    raw, _ = RAW[shape]
    await _store(session_factory, ids, raw)
    texts: list[str] = []
    async with as_role("user") as ac:
        answers = await field_answers(ac, ids, texts=texts)
    assert answers == dict.fromkeys(UNNAMED_ROWS, ({}, True)) | _CARRIER
    assert not any("stored-" in answer for answer in texts)
    for role in ("admin", "superadmin"):
        async with as_role(role) as ac:
            answers = await field_answers(ac, ids)
            for key in ("dev", "inst"):
                resp = await ac.get(f"/devices/{ids[key]}/internal", headers=INTERNAL)
                assert (resp.status_code, resp.json()["field_data"]) == (200, STORED)
        rows = UNNAMED_ROWS | {("list", "inst")}
        assert answers == dict.fromkeys(rows, (STORED, False)) | _CARRIER


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", list(RAW))
async def test_each_role_opens_the_template_and_an_admin_repairs_it(
    session_factory, ids, as_role, shape
):
    raw, answered = RAW[shape]
    await _store(session_factory, ids, raw)
    for role in READERS:
        async with as_role(role) as ac:
            assert (await ac.get("/templates")).status_code == 200
            for key in TEMPLATE_TYPES:
                single = await ac.get(f"/templates/{ids[key]}")
                assert single.status_code == 200, (role, key, single.text)
                assert single.json()["sections"] == ([] if role == "user" else answered)
                internal = await ac.get(f"/templates/{ids[key]}/internal", headers=INTERNAL)
                assert (internal.status_code, internal.json()["sections"]) == (200, answered)
    # No read changed the stored value.
    for key in TEMPLATE_TYPES:
        assert await _stored_text(session_factory, ids[key]) == raw
    async with as_role("admin") as ac:
        for key in TEMPLATE_TYPES:
            new = fields_named(*VALUED)
            saved = await ac.put(f"/templates/{ids[key]}", json={"sections": new})
            assert saved.status_code == 200, saved.text
    async with as_role("user") as ac:
        answers = await field_answers(ac, ids)
    for row in UNNAMED_ROWS:
        field_data, withheld = answers[row]
        assert withheld is False
        assert field_data["admin_password"] == REDACTED_VALUE
        assert field_data["host"] == "stored-host"


@pytest.mark.asyncio
async def test_a_template_that_names_its_fields_is_answered_by_them(ids, as_role):
    async with as_role("user") as ac:
        answers = await field_answers(ac, ids)
    dynamic = {**STORED, "admin_password": REDACTED_VALUE}
    masked = {**dynamic, "mgmt": REDACTED_VALUE, "count": REDACTED_VALUE}
    expected = {
        row: (dynamic if row[1] == "inst" else masked, False) for row in UNNAMED_ROWS
    } | _CARRIER
    assert answers == expected


@pytest.fixture
def with_token(session_factory):
    """A client whose caller is a signed token, read by the service's own check."""

    async def override_get_db():
        async with session_factory() as session:
            yield session

    def client(role: str) -> AsyncClient:
        app.dependency_overrides[get_db] = override_get_db
        claims = {"sub": str(USER_ID), "username": "u", "role": role}
        token = jwt.encode(claims, settings.secret_key, algorithm="HS256")
        return AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": f"Bearer {token}"},
        )

    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("template_type", TEMPLATE_TYPES)
@pytest.mark.parametrize("shape", list(RAW))
async def test_a_save_must_define_every_field_the_rows_store(
    session_factory, ids, with_token, shape, template_type
):
    """INV-TPL-35 with the callers' own tokens: a save and an import row, a dry run
    included, that leave a field out change nothing; one that defines each is stored."""
    raw, _ = RAW[shape]
    await _store(session_factory, ids, raw)
    path = f"/templates/{ids[template_type]}"
    partial = fields_named("host", "mgmt")
    detail = MISSING + "admin_password, count"
    async with with_token("user") as ac:
        assert (await ac.put(path, json={"sections": partial})).status_code == 403
    async with with_token("admin") as ac:
        refused = await ac.put(path, json={"sections": partial, "description": "changed"})
        assert (refused.status_code, refused.json()) == (409, {"detail": detail})
        name = (await ac.get(path)).json()["name"]
        row = {"name": name, "template_type": template_type, "sections": partial}
        for dry_run in ("true", "false"):
            resp = await ac.post(
                "/templates/import",
                params={"dry_run": dry_run},
                files={"file": ("t.json", json.dumps([row]).encode(), "application/json")},
            )
            assert resp.status_code == 200, resp.text
            [answer] = resp.json()["rows"]
            assert (answer["action"], answer["reason"]) == ("reject", detail)
        assert await _stored_text(session_factory, ids[template_type]) == raw
        assert (await ac.get(path)).json()["description"] is None
        saved = await ac.put(path, json={"sections": fields_named(*VALUED)})
        assert saved.status_code == 200, saved.text
    row_key, read = {
        "device": ("dev", "/devices"),
        "dynamic": ("inst", "/devices"),
        "port": ("eth0", "/ports"),
    }[template_type]
    async with with_token("user") as ac:
        answer = (await ac.get(f"{read}/{ids[row_key]}")).json()
    assert answer["field_data_withheld"] is False
    assert answer["field_data"] == {**STORED, "admin_password": REDACTED_VALUE}


@pytest.mark.asyncio
async def test_a_stored_value_holding_an_escaped_nul_does_not_stop_the_save(
    session_factory, ids, with_token
):
    """The `json` column takes an escaped NUL, which PostgreSQL's own functions over
    the value refuse; the save reads the keys beside it."""
    await _store(session_factory, ids, "null")
    async with session_factory() as s:
        await s.execute(
            text("UPDATE devices SET field_data = CAST(:raw AS json) WHERE id = :id"),
            {"raw": '{"host": "a\\u0000b"}', "id": ids["dev"]},
        )
        await s.commit()
    async with with_token("admin") as ac:
        path = f"/templates/{ids['device']}"
        refused = await ac.put(path, json={"sections": fields_named("mgmt")})
        assert (refused.status_code, refused.json()) == (409, {"detail": MISSING + "host"})
        saved = await ac.put(path, json={"sections": fields_named("host")})
        assert saved.status_code == 200, saved.text
