"""Postgres-live proof that a device import which names the template it was made from writes a
row only on that template as its sender read it (INV-BULK-34), whatever changes the template
while the import runs. SQLite has no row locks to show it with.

Through the real route, each request's session on its own connection:

- a change that arrives after a row was judged and before its device is stored waits until
  the device is, and every row after it is refused;
- a change, a rename, or a delete that is under way when a row is judged makes the row wait;
  it is refused once the change commits and written once it is undone;
- two imports on one template do not wait for each other;
- a refused row lets go of the template at once, and not when the import ends;
- every write of a template that an API caller has moves the version, whichever field it
  sends, and a device created or updated on the template does not;
- imports and changes at the same moment: each created device is on the template as it was
  read, and no row is written after one that was refused for the change.

A step that must wait goes on only once PostgreSQL reports a backend waiting on a lock, so
no step depends on timing.

Env contract identical to the other live suites (HERD_TEST_PG_DSN, HERD_TEST_PG_REQUIRED).
Each test runs in a scratch schema of its own (issue #2245).
"""

from __future__ import annotations

import asyncio
import json
import random
import uuid

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device
from app.models.device_group import DeviceGroup
from app.models.driver_package import DriverPackage
from app.models.template import DeviceTemplate
from app.schemas.template import TemplateUpdate
from app.services import bulk_service
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

ADMIN = {"sub": "00000000-0000-0000-0000-00000000a034", "role": "admin", "username": "pg"}
CHANGED = bulk_service.TEMPLATE_CHANGED_REASON.format(name="Leaf")
GONE = bulk_service.TEMPLATE_GONE_REASON.format(name="Leaf")
CREATED = ("create", None)
# Rounds of imports beside a change, few enough for the gate.
ROUNDS = 60

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


def _sections(unit: int = 7, label: str = "Unit") -> list[dict]:
    """One state of the template: `unit` tells two of them apart, also by the devices created."""
    return [
        {
            "name": "Site",
            "fields": [
                {"key": "rack", "label": "Rack", "type": "string", "required": True},
                {"key": "unit", "label": label, "type": "number", "default": unit},
            ],
        }
    ]


@pytest.fixture
async def schema():
    async with scratch_schema(PG_DSN, Base.metadata, "template_read") as name:
        yield name


@pytest.fixture
async def sessions(schema):
    engine = create_async_engine(
        PG_DSN,
        connect_args={"server_settings": {"search_path": schema, "application_name": schema}},
    )
    await assert_connected_schema(engine, schema)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        for name, kind in (("drv", "L2"), ("drv 2", "L2")):
            db.add(
                DriverPackage(
                    name=name,
                    filename=name,
                    storage_key=name,
                    size_bytes=1,
                    sha256="0",
                    uploaded_by="x",
                    connection_type=kind,
                )
            )
        db.add(DeviceGroup(name="No Pool"))
        await db.commit()
    yield factory
    await engine.dispose()


@pytest.fixture
async def client(sessions):
    async def pg_db():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_db] = pg_db
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _template(client, sessions, name: str = "Leaf") -> dict:
    async with sessions() as db:
        found = await db.execute(select(DriverPackage.id).where(DriverPackage.name == "drv"))
        driver = str(found.scalar_one())
    body = {
        "name": name,
        "template_type": "device",
        "driver_id": driver,
        "vendor": "v",
        "model": "m",
        "sections": _sections(),
    }
    resp = await client.post("/templates", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _import(client, template: dict, names: list[str], **params) -> list[tuple]:
    rows = [
        {
            "name": name,
            "template_name": template["name"],
            "topology_type": "PHYSICAL",
            "field_data": {"rack": "r"},
        }
        for name in names
    ]
    read = {"template_id": template["id"], "template_updated_at": template["updated_at"]}
    resp = await client.post(
        "/devices/import",
        params={**read, **params},
        files={"file": ("devices.json", json.dumps(rows))},
    )
    assert resp.status_code == 200, resp.text
    return [(row["action"], row["reason"]) for row in resp.json()["rows"]]


async def _units(sessions) -> dict[str, int]:
    """The state of the template each stored device was created on, by the device's name."""
    async with sessions() as db:
        found = await db.execute(select(Device.name, Device.field_data))
        return {name: data["unit"] for name, data in found}


async def _until_waiting(sessions, schema: str) -> None:
    """Until one of this test's backends waits for a lock."""
    query = text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE application_name = :name AND wait_event_type = 'Lock'"
    )
    async with asyncio.timeout(20), sessions() as db:
        while not await db.scalar(query, {"name": schema}):
            await db.rollback()
            await asyncio.sleep(0.01)


CHANGES = {
    "its fields": {"sections": _sections(8)},
    "its name": {"name": "Leaf 2"},
    "a label": {"sections": _sections(label="U")},
}


@pytest.mark.parametrize("values", CHANGES.values(), ids=CHANGES)
async def test_a_change_waits_for_the_row_that_was_judged(
    client, sessions, schema, monkeypatch, values
):
    template = await _template(client, sessions)
    judged, changes = [], []
    create_device, import_row = bulk_service.create_device, bulk_service._import_device_row

    async def create(db, data, **kwargs):
        if data.name == "d1":
            path = f"/templates/{template['id']}"
            changes.append(asyncio.create_task(client.put(path, json=values)))
            await _until_waiting(sessions, schema)
            judged.append(changes[0].done())
        return await create_device(db, data, **kwargs)

    async def row(db, index, *args):
        if index == 2:
            # Nothing holds the template between two rows, so the change can end.
            assert (await changes[0]).status_code == 200
        return await import_row(db, index, *args)

    monkeypatch.setattr(bulk_service, "create_device", create)
    monkeypatch.setattr(bulk_service, "_import_device_row", row)
    ends = await _import(client, template, [f"d{i}" for i in range(4)])
    assert judged == [False] and ends == [CREATED] * 2 + [("reject", CHANGED)] * 2
    assert await _units(sessions) == {"d0": 7, "d1": 7}


async def test_two_imports_hold_one_template_together(client, sessions, monkeypatch):
    """A row that was judged and is not stored yet makes no row of another import wait."""
    template = await _template(client, sessions)
    real, others = bulk_service.create_device, []

    async def create(db, data, **kwargs):
        if data.name == "a":
            async with asyncio.timeout(20):
                others.append(await _import(client, template, ["b", "c"]))
        return await real(db, data, **kwargs)

    monkeypatch.setattr(bulk_service, "create_device", create)
    assert await _import(client, template, ["a"]) == [CREATED]
    assert others == [[CREATED] * 2] and set(await _units(sessions)) == {"a", "b", "c"}


@pytest.mark.parametrize("create_only", [True, False])
@pytest.mark.parametrize("is_kept", [True, False], ids=["committed", "undone"])
@pytest.mark.parametrize("what", ["fields", "name", "delete"])
async def test_a_row_waits_for_a_change_that_is_under_way(
    client, sessions, schema, what, is_kept, create_only
):
    template = await _template(client, sessions)
    its = DeviceTemplate.id == uuid.UUID(template["id"])
    values = {"fields": {"sections": _sections(8)}, "name": {"name": "Leaf 2"}}
    statement = (
        delete(DeviceTemplate).where(its)
        if what == "delete"
        else update(DeviceTemplate).where(its).values(**values[what])
    )
    async with sessions() as other:
        await other.execute(statement)
        sent = asyncio.create_task(_import(client, template, ["a", "b"], create_only=create_only))
        await _until_waiting(sessions, schema)
        assert not sent.done() and await _units(sessions) == {}
        await (other.commit() if is_kept else other.rollback())
    refused = ("reject", GONE if what == "delete" else CHANGED)
    assert await sent == ([refused] * 2 if is_kept else [CREATED] * 2)
    assert await _units(sessions) == ({} if is_kept else {"a": 7, "b": 7})


@pytest.mark.parametrize(
    "first",
    [{"topology_type": None}, {"field_data": {"rack": "r", "nope": 1}}, {"name": "old"}],
    ids=["no topology type", "an unknown field", "a device of another template"],
)
async def test_a_refused_row_lets_go_of_the_template_at_once(client, sessions, monkeypatch, first):
    """Before the next row, and so long before the end of a file of refused rows."""
    template, spine = [await _template(client, sessions, name) for name in ("Leaf", "Spine")]
    assert await _import(client, spine, ["old"]) == [CREATED]
    real = bulk_service._import_device_row

    async def row(db, index, raw_row, *args):
        if index == 0:
            return await real(db, index, {**raw_row, **first}, first.get("name", "a"), *args[1:])
        async with sessions() as other, asyncio.timeout(20):
            await other.execute(text("SET LOCAL lock_timeout = '2s'"))
            its = DeviceTemplate.id == uuid.UUID(template["id"])
            await other.execute(update(DeviceTemplate).where(its).values(description="x"))
            await other.commit()
        return await real(db, index, raw_row, *args)

    monkeypatch.setattr(bulk_service, "_import_device_row", row)
    [refused, after] = await _import(client, template, ["a", "b"])
    assert refused[0] == "reject" and refused[1] != CHANGED
    assert after == ("reject", CHANGED)


async def test_every_write_of_a_template_moves_its_version(client, sessions):
    """Each field an update can send, alone: one added to the schema fails here until it has a
    value. Each import with the version read before it is refused."""
    async with sessions() as db:
        found = await db.execute(select(DriverPackage.id).where(DriverPackage.name == "drv 2"))
        driver = str(found.scalar_one())
    values = {
        "name": "Leaf 2",
        "driver_id": driver,
        "sections": _sections(8),
        **{key: "x" for key in ("icon", "description", "vendor", "model", "part_number")},
        "exclusive": False,
        "poll_interval_seconds": 77,
    }
    # A device template has no hypervisor and no port template, so no update of one can
    # change either.
    assert set(values) == set(TemplateUpdate.model_fields) - {"hypervisor_id", "port_template_id"}
    template = await _template(client, sessions)
    for n, (key, value) in enumerate(values.items()):
        resp = await client.put(f"/templates/{template['id']}", json={key: value})
        assert resp.status_code == 200, resp.text
        assert resp.json()["updated_at"] != template["updated_at"], key
        assert await _import(client, template, [f"d{n}"]) == [("reject", _changed(template))]
        template = resp.json()
    file = [{"name": "Leaf 2", "description": "by a file"}]
    sent = {"file": ("templates.json", json.dumps(file))}
    report = (await client.post("/templates/import", files=sent)).json()
    assert report["updated"] == 1
    assert await _import(client, template, ["e"]) == [("reject", _changed(template))]


def _changed(template: dict) -> str:
    return bulk_service.TEMPLATE_CHANGED_REASON.format(name=template["name"])


async def test_a_device_on_the_template_does_not_move_its_version(client, sessions):
    """Created, updated, and deleted, by an import and by hand: the version stays good."""
    template = await _template(client, sessions)
    for _ in range(2):
        ends = await _import(client, template, ["a", "b"])
        assert {reason for _, reason in ends} == {None}
    body = {"template_id": template["id"], "topology_type": "PHYSICAL", "field_data": {"rack": "r"}}
    made = (await client.post("/devices", json={**body, "name": "c"})).json()
    assert (await client.put(f"/devices/{made['id']}", json={"name": "c2"})).status_code == 200
    async with sessions() as db:
        await db.execute(delete(Device).where(Device.id == uuid.UUID(made["id"])))
        await db.commit()
    assert (await client.get(f"/templates/{template['id']}")).json() == template
    assert await _import(client, template, ["d"]) == [CREATED]


async def test_imports_beside_changes_at_the_same_moment(client, sessions):
    """Two imports on one template, a change of it, and an import on another template that
    nobody changes."""
    rng = random.Random(34)
    cut = 0
    for n in range(ROUNDS):
        template = await _template(client, sessions, f"T{n}")
        other = await _template(client, sessions, f"O{n}")
        path = f"/templates/{template['id']}"
        values = rng.choice([{"sections": _sections(8)}, {"name": f"T{n} new"}])

        async def change(seconds=rng.random() * 0.03, path=path, values=values):
            await asyncio.sleep(seconds)
            return await client.put(path, json=values)

        first, second, honest, changed = await asyncio.gather(
            _import(client, template, [f"a{n}-{i}" for i in range(4)]),
            _import(client, template, [f"b{n}-{i}" for i in range(4)]),
            _import(client, other, [f"o{n}-{i}" for i in range(4)]),
            change(),
        )
        assert changed.status_code == 200 and honest == [CREATED] * 4
        for ends in (first, second):
            created = ends.count(CREATED)
            refused = ("reject", _changed(template))
            assert ends == [CREATED] * created + [refused] * (4 - created)
            cut += 0 < created < 4
    assert set((await _units(sessions)).values()) == {7}
    assert cut, "no change arrived while an import ran"
