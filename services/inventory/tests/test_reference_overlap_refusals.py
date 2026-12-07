"""A delete and a write that overlap on a reference answer that reference's documented
refusal, in either order, never a 500 (issue #1829).

The references that a database foreign key can refuse (every other one cascades or
sets null, INV-DEV-12):

- `devices.template_id` and `ports.template_id` to `device_templates.id`: a template
  delete overlapping a device create, a dynamic instance create, a port create, or a
  port bulk create (INV-TPL-19, INV-DEV-11, INV-PORT-3);
- `device_templates.hypervisor_id` to `hypervisors.id`: a hypervisor delete
  overlapping a dynamic template create (INV-HYP-7);
- `ports.device_id` to `devices.id` (ON DELETE CASCADE): a device delete overlapping
  a port create or a port bulk create, refused at the port's insert, and a port update
  whose row the cascade removed (INV-PORT-3, INV-PORT-7).

The races here run through the real routes on a file-backed SQLite with foreign keys
enforced, each sequenced at a fixed point: the other request's row is committed from a
second connection just before the delete's DELETE statement, or just before the
write's commit, so SQLite's own foreign-key check refuses the statement. SQLite checks
these keys at the end of each statement, so a refusal at the commit is made by
replacing the commit for the request; a refusal that is not a foreign key is made the
same way with another SQLSTATE. The same races on two real PostgreSQL sessions are in
`test_reference_overlap_races_live_pg.py`.
"""

import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device, DeviceStatus
from app.models.driver_package import DriverPackage
from app.models.hypervisor import Hypervisor
from app.models.port import Port
from app.models.template import DeviceTemplate
from app.services import hypervisor_service, port_service, template_service
from fastapi import HTTPException
from herd_common.enums import TopologyType
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.sql.dml import Delete

ADMIN = {"sub": "00000000-0000-0000-0000-000000000001", "username": "admin", "role": "admin"}
TEMPLATE_DEVICES = {"detail": "Cannot delete template: devices still reference it"}
TEMPLATE_PORTS = {"detail": "Cannot delete template: ports still reference it"}
HYPERVISOR_IN_USE = {"detail": "Cannot delete hypervisor: templates still reference it"}
PORT_REFUSED = {"detail": "Port violates a database constraint"}

_REAL_EXECUTE = AsyncSession.execute
_REAL_COMMIT = AsyncSession.commit


class _PgOrig(Exception):
    """An asyncpg-shaped refusal: the class is its SQLSTATE, the text says nothing."""

    def __init__(self, sqlstate: str) -> None:
        super().__init__("refused")
        self.sqlstate = sqlstate


def _refusal(sqlstate: str) -> IntegrityError:
    return IntegrityError("STATEMENT", {}, _PgOrig(sqlstate))


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'inventory.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def _enforce_foreign_keys(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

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
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _add(sessions, *rows):
    async with sessions() as s:
        for row in rows:
            s.add(row)
            await s.flush()
        await s.commit()
    return rows


def _driver(connection_type: str = "Management") -> DriverPackage:
    tag = uuid.uuid4().hex[:8]
    return DriverPackage(
        name=f"drv-{tag}",
        connection_type=connection_type,
        filename="d.zip",
        storage_key=f"drivers/{tag}",
        size_bytes=1,
        sha256=tag,
        uploaded_by="admin",
    )


def _template(template_type: str, **kw) -> DeviceTemplate:
    return DeviceTemplate(
        name=f"tpl-{uuid.uuid4().hex[:8]}",
        template_type=template_type,
        vendor="V",
        model="M",
        sections=[],
        **kw,
    )


def _device(template_id) -> Device:
    return Device(
        name=f"dev-{uuid.uuid4().hex[:8]}",
        template_id=template_id,
        topology_type=TopologyType.PHYSICAL,
        status=DeviceStatus.AVAILABLE,
        field_data={},
    )


def _hypervisor() -> Hypervisor:
    return Hypervisor(
        name=f"hv-{uuid.uuid4().hex[:8]}",
        endpoint="https://hv.example",
        hypervisor_type="proxmox",
        secret_id=uuid.uuid4(),
    )


async def _count(sessions, model, *where) -> int:
    async with sessions() as s:
        return (await s.execute(select(func.count()).select_from(model).where(*where))).scalar()


@contextmanager
def _before_delete_of(table: str, step):
    """The request awaits `step()` once, after its reference counts and before its
    DELETE statement on `table`."""
    done: list[bool] = []

    async def execute(self, statement, *args, **kwargs):
        if isinstance(statement, Delete) and statement.table.name == table and not done:
            done.append(True)
            await step()
        return await _REAL_EXECUTE(self, statement, *args, **kwargs)

    with patch.object(AsyncSession, "execute", execute):
        yield done


@contextmanager
def _delete_statement_raising(table: str, exc: Exception):
    async def execute(self, statement, *args, **kwargs):
        if isinstance(statement, Delete) and statement.table.name == table:
            raise exc
        return await _REAL_EXECUTE(self, statement, *args, **kwargs)

    with patch.object(AsyncSession, "execute", execute):
        yield


@contextmanager
def _commit_refused(exc: Exception, step=None):
    """The request's first commit is refused: its transaction is rolled back, as a
    refused commit is, `step()` (another request's commit) runs, and `exc` is raised.
    Later commits pass through."""
    done: list[bool] = []

    async def commit(self):
        if not done:
            done.append(True)
            await self.rollback()
            if step is not None:
                await step()
            raise exc
        await _REAL_COMMIT(self)

    with patch.object(AsyncSession, "commit", commit):
        yield done


# ---- the delete side: template delete and hypervisor delete (INV-TPL-19, INV-HYP-7) ----


@pytest.fixture
async def device_template(sessions):
    (driver,) = await _add(sessions, _driver())
    (template,) = await _add(sessions, _template("device", driver_id=driver.id))
    return template


@pytest.fixture
async def port_template(sessions):
    (template,) = await _add(sessions, _template("port"))
    return template


@pytest.mark.parametrize("referenced_by", ["device", "port"])
async def test_a_reference_committed_after_the_counts_makes_the_template_delete_answer_409(
    client, sessions, device_template, port_template, referenced_by
):
    """The foreign key refuses the DELETE statement; the answer names what references
    the template, as the counts would have, and the template stays. Once the reference
    is gone the delete answers 204."""
    (host,) = await _add(sessions, _device(device_template.id))
    target = device_template if referenced_by == "device" else port_template
    added: list = []

    async def commit_a_reference():
        if referenced_by == "device":
            added.extend(await _add(sessions, _device(target.id)))
        else:
            added.extend(
                await _add(
                    sessions,
                    Port(name="p1", device_id=host.id, template_id=target.id, field_data={}),
                )
            )

    if referenced_by == "device":
        # The host device itself would be counted: delete a fresh device template.
        (driver,) = await _add(sessions, _driver())
        (target,) = await _add(sessions, _template("device", driver_id=driver.id))

    with _before_delete_of("device_templates", commit_a_reference) as done:
        refused = await client.delete(f"/templates/{target.id}")

    assert done == [True]
    assert refused.status_code == 409
    assert refused.json() == (TEMPLATE_DEVICES if referenced_by == "device" else TEMPLATE_PORTS)
    assert (await client.get(f"/templates/{target.id}")).status_code == 200

    async with sessions() as s:
        model = Device if referenced_by == "device" else Port
        await s.execute(delete(model).where(model.id == added[0].id))
        await s.commit()
    assert (await client.delete(f"/templates/{target.id}")).status_code == 204
    assert (await client.get(f"/templates/{target.id}")).status_code == 404


@pytest.mark.parametrize("referenced_by", ["device", "port"])
async def test_a_template_delete_refused_at_its_commit_answers_the_count_checks_409(
    client, sessions, device_template, port_template, referenced_by
):
    (host,) = await _add(sessions, _device(device_template.id))
    if referenced_by == "device":
        (driver,) = await _add(sessions, _driver())
        (target,) = await _add(sessions, _template("device", driver_id=driver.id))
    else:
        target = port_template

    async def commit_a_reference():
        if referenced_by == "device":
            await _add(sessions, _device(target.id))
        else:
            await _add(
                sessions, Port(name="p1", device_id=host.id, template_id=target.id, field_data={})
            )

    with _commit_refused(_refusal("23503"), commit_a_reference) as done:
        refused = await client.delete(f"/templates/{target.id}")

    assert done == [True]
    assert refused.status_code == 409
    assert refused.json() == (TEMPLATE_DEVICES if referenced_by == "device" else TEMPLATE_PORTS)
    assert await _count(sessions, DeviceTemplate, DeviceTemplate.id == target.id) == 1


async def test_a_template_delete_refused_by_a_reference_gone_again_answers_the_device_409(
    client, sessions, device_template
):
    """The reference that refused the delete was removed before the counts ran again:
    the answer is still the device 409, and the template stays (INV-TPL-19)."""
    with _commit_refused(_refusal("23503")):
        refused = await client.delete(f"/templates/{device_template.id}")
    assert refused.status_code == 409
    assert refused.json() == TEMPLATE_DEVICES
    assert await _count(sessions, DeviceTemplate, DeviceTemplate.id == device_template.id) == 1


@pytest.mark.parametrize("where", ["statement", "commit"])
async def test_a_template_delete_refused_for_another_reason_is_not_the_reference_409(
    sessions, device_template, where
):
    """Only a foreign-key refusal (SQLSTATE 23503) is "still referenced": another
    integrity error propagates, and the template stays."""
    refusal = _refusal("23514")
    guard = (
        _delete_statement_raising("device_templates", refusal)
        if where == "statement"
        else _commit_refused(refusal)
    )
    async with sessions() as db:
        with guard, pytest.raises(IntegrityError) as raised:
            await template_service.delete_template(db, device_template.id)
    assert raised.value is refusal
    assert await _count(sessions, DeviceTemplate, DeviceTemplate.id == device_template.id) == 1


async def test_a_template_deleted_by_another_request_after_the_read_answers_404(
    client, sessions, device_template
):
    async def delete_it_first():
        async with sessions() as other:
            await other.execute(
                delete(DeviceTemplate).where(DeviceTemplate.id == device_template.id)
            )
            await other.commit()

    with _before_delete_of("device_templates", delete_it_first) as done:
        resp = await client.delete(f"/templates/{device_template.id}")
    assert done == [True]
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Template not found"}


@pytest.fixture
async def hypervisor(sessions):
    (hv,) = await _add(sessions, _hypervisor())
    return hv


async def _commit_a_dynamic_template(sessions, hypervisor_id) -> DeviceTemplate:
    (driver,) = await _add(sessions, _driver("Hypervisor"))
    (template,) = await _add(
        sessions, _template("dynamic", driver_id=driver.id, hypervisor_id=hypervisor_id)
    )
    return template


async def test_a_template_committed_after_the_count_makes_the_hypervisor_delete_answer_409(
    client, sessions, hypervisor
):
    added: list = []

    async def commit_a_template():
        added.append(await _commit_a_dynamic_template(sessions, hypervisor.id))

    with _before_delete_of("hypervisors", commit_a_template) as done:
        refused = await client.delete(f"/hypervisors/{hypervisor.id}")

    assert done == [True]
    assert refused.status_code == 409
    assert refused.json() == HYPERVISOR_IN_USE
    assert (await client.get(f"/hypervisors/{hypervisor.id}")).status_code == 200

    async with sessions() as s:
        await s.execute(delete(DeviceTemplate).where(DeviceTemplate.id == added[0].id))
        await s.commit()
    assert (await client.delete(f"/hypervisors/{hypervisor.id}")).status_code == 204
    assert (await client.get(f"/hypervisors/{hypervisor.id}")).status_code == 404


async def test_a_hypervisor_delete_refused_at_its_commit_answers_the_count_checks_409(
    client, sessions, hypervisor
):
    async def commit_a_template():
        await _commit_a_dynamic_template(sessions, hypervisor.id)

    with _commit_refused(_refusal("23503"), commit_a_template) as done:
        refused = await client.delete(f"/hypervisors/{hypervisor.id}")
    assert done == [True]
    assert refused.status_code == 409
    assert refused.json() == HYPERVISOR_IN_USE
    assert await _count(sessions, Hypervisor, Hypervisor.id == hypervisor.id) == 1


@pytest.mark.parametrize("where", ["statement", "commit"])
async def test_a_hypervisor_delete_refused_for_another_reason_is_not_the_reference_409(
    sessions, hypervisor, where
):
    refusal = _refusal("23514")
    guard = (
        _delete_statement_raising("hypervisors", refusal)
        if where == "statement"
        else _commit_refused(refusal)
    )
    async with sessions() as db:
        with guard, pytest.raises(IntegrityError) as raised:
            await hypervisor_service.delete_hypervisor(db, hypervisor.id)
    assert raised.value is refusal
    assert await _count(sessions, Hypervisor, Hypervisor.id == hypervisor.id) == 1


async def test_a_hypervisor_deleted_by_another_request_after_the_read_answers_404(
    client, sessions, hypervisor
):
    async def delete_it_first():
        async with sessions() as other:
            await other.execute(delete(Hypervisor).where(Hypervisor.id == hypervisor.id))
            await other.commit()

    with _before_delete_of("hypervisors", delete_it_first) as done:
        resp = await client.delete(f"/hypervisors/{hypervisor.id}")
    assert done == [True]
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Hypervisor not found"}


async def test_a_dynamic_template_naming_a_deleted_hypervisor_answers_422(
    client, sessions, hypervisor
):
    """The other order of the hypervisor pair: the hypervisor is gone when the dynamic
    template's insert reaches the database (the create does not read it first), and
    the create answers its documented 422 (INV-TPL-14), storing nothing."""
    (driver,) = await _add(sessions, _driver("Hypervisor"))
    async with sessions() as s:
        await s.execute(delete(Hypervisor).where(Hypervisor.id == hypervisor.id))
        await s.commit()

    resp = await client.post(
        "/templates",
        json={
            "name": "late-vm",
            "template_type": "dynamic",
            "driver_id": str(driver.id),
            "hypervisor_id": str(hypervisor.id),
            "sections": [{"name": "Instance", "fields": []}],
        },
    )
    assert resp.status_code == 422
    assert resp.json() == {"detail": "Referenced hypervisor or driver does not exist"}
    assert await _count(sessions, DeviceTemplate, DeviceTemplate.name == "late-vm") == 0


# ---- the write side: port create, bulk create, update (INV-PORT-3, INV-PORT-7) ----


@contextmanager
def _before_the_first_commit(step):
    """The write awaits `step()` once, after its reads and checks and just before its
    commit; later commits pass through."""
    pending = [step]

    async def commit(self):
        if pending:
            await pending.pop()()
        await _REAL_COMMIT(self)

    with patch.object(AsyncSession, "commit", commit):
        yield pending


async def _delete_row(sessions, model, row_id):
    async with sessions() as s:
        await s.execute(delete(model).where(model.id == row_id))
        await s.commit()


@pytest.fixture
async def device_with_port_template(sessions, device_template, port_template):
    (device,) = await _add(sessions, _device(device_template.id))
    return device, port_template


@pytest.mark.parametrize("deleted", ["device", "port template"])
@pytest.mark.parametrize("write", ["create", "bulk create"])
async def test_a_port_write_whose_reference_was_deleted_after_its_read_answers_409(
    client, sessions, device_with_port_template, deleted, write
):
    """The device (whose delete would cascade to the port) or the port template is
    deleted by another request after the port write read it: the foreign key refuses
    the insert at the commit, the write answers 409 `Port violates a database
    constraint`, as a device create answers the same overlap (INV-DEV-11), and no port
    is stored."""
    device, port_template = device_with_port_template
    if deleted == "device":
        step = lambda: _delete_row(sessions, Device, device.id)  # noqa: E731
    else:
        step = lambda: _delete_row(sessions, DeviceTemplate, port_template.id)  # noqa: E731

    body = {"template_id": str(port_template.id), "field_data": {}}
    if write == "create":
        url, body = f"/devices/{device.id}/ports", {**body, "name": "eth0"}
    else:
        url = f"/devices/{device.id}/ports/bulk"
        body = {**body, "name_prefix": "eth", "starting_index": 0, "instances": 3}
    with _before_the_first_commit(step) as pending:
        resp = await client.post(url, json=body)

    assert pending == []
    assert resp.status_code == 409
    assert resp.json() == PORT_REFUSED
    assert await _count(sessions, Port) == 0


async def test_a_port_write_refused_for_another_reason_answers_the_same_409(
    client, sessions, device_with_port_template
):
    device, port_template = device_with_port_template
    with _commit_refused(_refusal("23514")):
        resp = await client.post(
            f"/devices/{device.id}/ports",
            json={"name": "eth0", "template_id": str(port_template.id), "field_data": {}},
        )
    assert resp.status_code == 409
    assert resp.json() == PORT_REFUSED
    assert await _count(sessions, Port) == 0


@pytest.mark.parametrize(
    "body", [{"name": "eth9"}, {"field_data": {}}], ids=["rename", "nothing changed"]
)
async def test_a_port_update_whose_device_was_deleted_after_its_read_answers_404(
    client, sessions, device_with_port_template, body
):
    """The device's delete cascades to the port after the update read it: the update
    changes no row (or, sending what is stored, writes none and finds the row gone
    when it reads it back) and answers an unknown port's 404, not a 500."""
    device, port_template = device_with_port_template
    (port,) = await _add(
        sessions,
        Port(name="eth0", device_id=device.id, template_id=port_template.id, field_data={}),
    )
    with (
        patch.object(port_service, "assert_port_uncabled", new=AsyncMock(return_value=None)),
        _before_the_first_commit(lambda: _delete_row(sessions, Device, device.id)) as pending,
    ):
        resp = await client.put(f"/ports/{port.id}", json=body)
    assert pending == []
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Port not found"}
    assert await _count(sessions, Port) == 0


async def test_a_port_update_refused_at_its_commit_answers_409(sessions, device_with_port_template):
    device, port_template = device_with_port_template
    (port,) = await _add(
        sessions,
        Port(name="eth0", device_id=device.id, template_id=port_template.id, field_data={}),
    )
    from app.schemas.port import PortUpdate  # noqa: PLC0415

    async with sessions() as db:
        with _commit_refused(_refusal("23514")), pytest.raises(HTTPException) as refused:
            await port_service.update_port(db, port.id, PortUpdate(field_data={}))
    assert (refused.value.status_code, refused.value.detail) == (409, PORT_REFUSED["detail"])
