"""A device and its "No Pool" membership are stored together or not at all, on SQLite
through the real routes (issue #2599, INV-DEV-4, INV-BULK-7, INV-DYN-6): what a create
leaves when its membership is refused, or its read-back fails, and how much a create asks
of the database. The faults only PostgreSQL has, and every race, are in
`test_device_stored_with_its_group_live_pg.py`.

SQLite keeps what a transaction wrote before a refused statement, so a create that did not
roll back would show here as a device the next commit of the same session stores.
"""

import asyncio
import io
import json
import uuid
from unittest.mock import patch

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device
from app.models.device_group import DeviceGroup, DeviceGroupDevice
from app.models.template import DeviceTemplate
from app.services import inventory_service
from herd_common.enums import TopologyType
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as NoFreeConnection
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

ADMIN = {"sub": "00000000-0000-0000-0000-000000000009", "role": "admin", "username": "a"}
CREATORS = ["device create", "dynamic instance create"]


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'inventory.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def client(sessions):
    async def db():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_db] = db
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def templates(sessions):
    """The "No Pool" group and one template for each creator, by the creator's name."""
    common = {"vendor": "V", "model": "M", "sections": []}
    rows = {
        "device create": DeviceTemplate(name="tpl", template_type="device", **common),
        "dynamic instance create": DeviceTemplate(name="dyn", template_type="dynamic", **common),
    }
    async with sessions() as s:
        s.add_all([DeviceGroup(name="No Pool"), *rows.values()])
        await s.commit()
    return {creator: row.id for creator, row in rows.items()}


async def _refuse_the_membership_of(sessions, name: str) -> None:
    async with sessions() as s:
        await s.execute(
            text(
                "CREATE TRIGGER staged BEFORE INSERT ON device_group_devices "
                f"WHEN (SELECT name FROM devices WHERE id = NEW.device_id) = '{name}' "
                "BEGIN SELECT RAISE(ABORT, 'staged'); END"
            )
        )
        await s.commit()


async def _stored(sessions) -> dict[str, str | None]:
    """Each stored device's name with the name of its group."""
    async with sessions() as s:
        rows = await s.execute(
            select(Device.name, DeviceGroup.name)
            .outerjoin(DeviceGroupDevice, DeviceGroupDevice.device_id == Device.id)
            .outerjoin(DeviceGroup, DeviceGroup.id == DeviceGroupDevice.device_group_id)
        )
        return {device: group for device, group in rows.all()}


async def _create(client, templates, creator: str, name: str):
    body = {"name": name, "template_id": str(templates[creator])}
    if creator == "device create":
        return await client.post("/devices", json={**body, "topology_type": "PHYSICAL"})
    return await client.post(
        "/devices/internal",
        json={**body, "reservation_id": str(uuid.uuid4())},
        headers={"X-Internal-Token": "test-token"},
    )


async def _import(client, names, **params):
    rows = [{"name": n, "template_name": "tpl", "topology_type": "PHYSICAL"} for n in names]
    resp = await client.post(
        "/devices/import",
        params={"format": "json", **params},
        files={"file": ("f.json", io.BytesIO(json.dumps(rows).encode()))},
    )
    assert resp.status_code == 200
    return resp.json()["rows"]


@pytest.mark.parametrize("creator", CREATORS)
async def test_a_create_whose_membership_is_refused_stores_no_device(
    client, sessions, templates, creator
):
    await _refuse_the_membership_of(sessions, "refused")
    assert (await _create(client, templates, creator, "refused")).status_code == 500
    assert await _stored(sessions) == {}
    assert (await _create(client, templates, creator, "taken")).status_code == 201
    assert await _stored(sessions) == {"taken": "No Pool"}


@pytest.mark.parametrize("mode", [{}, {"create_only": "true"}], ids=["import", "create only"])
async def test_a_rejected_rows_device_is_not_stored_by_the_rows_after_it(
    client, sessions, templates, mode
):
    """The rows share one session, so a rejected row's device that was not rolled back
    would be stored by the next row's commit. The dry run gives the same rows."""
    await _refuse_the_membership_of(sessions, "b")
    rehearsed = await _import(client, ["a", "b", "c"], dry_run="true", **mode)
    assert await _stored(sessions) == {}
    committed = await _import(client, ["a", "b", "c"], **mode)
    assert committed == rehearsed
    assert [r["action"] for r in committed] == ["create", "reject", "create"]
    assert await _stored(sessions) == {"a": "No Pool", "c": "No Pool"}


FAILING_STEPS = {
    "the membership": (inventory_service, "add_device_to_no_pool"),
    "the read before the commit": (AsyncSession, "refresh"),
    "the commit": (AsyncSession, "commit"),
}


@pytest.mark.parametrize(
    "failure",
    [OperationalError("STATEMENT", {}, Exception("the connection is gone")), RuntimeError("other")],
    ids=lambda f: type(f).__name__,
)
@pytest.mark.parametrize("step", FAILING_STEPS)
async def test_the_one_place_a_device_is_stored_rolls_back_before_it_raises(
    sessions, templates, step, failure
):
    """Whatever fails after the device's insert, with whatever error, is raised as it came,
    and a caller that caught it and committed would store nothing."""
    async with sessions() as db:
        device = Device(
            name="refused",
            template_id=templates["device create"],
            topology_type=TopologyType.PHYSICAL,
            field_data={},
        )
        with (
            patch.object(*FAILING_STEPS[step], side_effect=failure) as failed,
            pytest.raises(type(failure)) as raised,
        ):
            await inventory_service._store_new_device(db, device)
        failed.assert_called_once()
        assert raised.value is failure
        await db.commit()
    assert await _stored(sessions) == {}


READ_BACK_FAILURES = [
    OperationalError("SELECT secret-statement", {}, Exception("secret-text")),
    # The pool's own error, which is no error of the database driver.
    NoFreeConnection("secret-text"),
]


@pytest.mark.parametrize("failure", READ_BACK_FAILURES, ids=lambda f: type(f).__name__)
@pytest.mark.parametrize("creator", CREATORS)
async def test_a_failed_read_back_is_answered_with_the_device_as_stored(
    client, sessions, templates, creator, failure, caplog
):
    """The create is committed, so a failure answer would say what is not so. The log names
    the error's class and none of its text."""
    with patch.object(inventory_service, "read_committed", side_effect=failure) as read_back:
        resp = await _create(client, templates, creator, "new")
    read_back.assert_awaited_once()
    assert resp.status_code == 201
    assert await _stored(sessions) == {"new": "No Pool"}
    assert resp.json() == (await client.get(f"/devices/{resp.json()['id']}")).json()
    assert f"read-back of a created device failed: {type(failure).__name__}" in caplog.text
    assert "secret" not in caplog.text


async def test_a_create_cut_off_at_its_read_back_stays_cut_off(sessions, templates):
    """A cancellation is not a read-back that failed: it is raised, never answered. The
    service function is called directly, since the application's middleware raises a
    request's cancellation again, whatever its handler does with it."""
    device = Device(
        name="cut",
        template_id=templates["device create"],
        topology_type=TopologyType.PHYSICAL,
        field_data={},
    )
    async with sessions() as db:
        with (
            patch.object(inventory_service, "read_committed", side_effect=asyncio.CancelledError),
            pytest.raises(asyncio.CancelledError),
        ):
            await inventory_service._store_new_device(db, device)
    assert await _stored(sessions) == {"cut": "No Pool"}


@pytest.mark.parametrize("creator", CREATORS)
async def test_a_create_is_one_transaction_of_five_statements(client, sessions, templates, creator):
    """The template, the device, its membership, the device as stored, one commit, and the
    read-back: a create that came to commit twice could again stop between the two."""
    asked: list[str] = []
    engine = sessions.kw["bind"].sync_engine
    event.listen(
        engine, "before_cursor_execute", lambda _c, _cur, sql, *_: asked.append(sql.split()[0])
    )
    event.listen(engine, "commit", lambda _c: asked.append("COMMIT"))
    assert (await _create(client, templates, creator, "new")).status_code == 201
    assert asked == ["SELECT", "INSERT", "INSERT", "SELECT", "COMMIT", "SELECT"]
