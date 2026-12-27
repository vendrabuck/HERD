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
  a port create or a port bulk create, refused at the port's insert (the create's
  unknown-device 404), and a port update whose row the cascade removed (INV-PORT-3,
  INV-PORT-7);
- `device_config_versions.device_id` and `device_config_apply_jobs.device_id`: a device
  delete overlapping a config version create or restore, a schedule, or a dry-run
  confirm (CFG-VER-5, CFG-JOB-7, CFG-JOB-12);
- `device_group_devices` to `devices.id` and `device_groups.id`: a device or group
  delete overlapping a group bulk add, refused at the commit or at the flush a later
  membership check makes (INV-GRP-6, INV-GRP-7).

Two same-row overlaps are here too: a create whose device another request deletes
between its commit and its read-back, and a PUT of a template, hypervisor, device,
device group, or driver whose row is deleted before or after its commit; each answers
the resource's 404 (issue #1829), and so does a device update that carries `field_data`
when the device goes between its read of the device and its read of the template. So do
every other read-back after a commit (a config version create or restore, a schedule, a
dry-run confirm, a template, hypervisor, device group, or driver create, the internal
status write) and a device deleted before its "No Pool" membership commits; a job whose
device is deleted after the scheduler's claim is not fired. Each write that tells a
duplicate apart (a device group create or update, a driver upload or update, a grant
add, the "No Pool" membership, the startup seed) answers a duplicate only for a unique
violation, and a grant add whose group is deleted answers the group's 404.

The races here run through the real routes on a file-backed SQLite with foreign keys
enforced, each sequenced at a fixed point: the other request's row is committed from a
second connection just before the delete's DELETE statement, or just before the
write's commit, so SQLite's own foreign-key check refuses the statement. SQLite checks
these keys at the end of each statement, so a refusal at the commit is made by
replacing the commit for the request; a refusal that is not a foreign key is made the
same way with another SQLSTATE. The same races on two real PostgreSQL sessions are in
`test_reference_overlap_races_live_pg.py`.
"""

import json
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app import main as main_module
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device, DeviceStatus
from app.models.device_config_apply_job import DeviceConfigApplyJob
from app.models.device_config_version import DeviceConfigVersion
from app.models.device_group import DeviceGroup, DeviceGroupDevice, DeviceGroupPermission
from app.models.driver_package import DriverPackage
from app.models.hypervisor import Hypervisor
from app.models.port import Port
from app.models.template import DeviceTemplate
from app.routers import apply_jobs, device_configs
from app.schemas.device_group import DeviceGroupUpdate
from app.services import (
    apply_scheduler,
    device_group_service,
    driver_service,
    hypervisor_service,
    inventory_service,
    port_service,
    template_service,
)
from fastapi import HTTPException
from herd_common.enums import TopologyType
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.sql import Select
from sqlalchemy.sql.dml import Delete

ADMIN = {"sub": "00000000-0000-0000-0000-000000000001", "username": "admin", "role": "admin"}
TEMPLATE_DEVICES = {"detail": "Cannot delete template: devices still reference it"}
TEMPLATE_PORTS = {"detail": "Cannot delete template: ports still reference it"}
HYPERVISOR_IN_USE = {"detail": "Cannot delete hypervisor: templates still reference it"}
PORT_REFUSED = {"detail": "Port violates a database constraint"}
DEVICE_NOT_FOUND = {"detail": "Device not found"}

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
async def test_a_port_write_whose_reference_was_deleted_after_its_read_answers_its_refusal(
    client, sessions, device_with_port_template, deleted, write
):
    """The device (whose delete would cascade to the port) or the port template is
    deleted by another request after the port write read it: the foreign key refuses
    the insert at the commit and no port is stored. A device gone answers the create's
    own unknown-device 404; a template gone answers 409 `Port violates a database
    constraint`, as a device create answers the same overlap (INV-DEV-11)."""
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
    if deleted == "device":
        assert (resp.status_code, resp.json()) == (404, DEVICE_NOT_FOUND)
    else:
        assert (resp.status_code, resp.json()) == (409, PORT_REFUSED)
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


# ---- a device deleted before a config write commits (CFG-VER-5, CFG-JOB-1, CFG-JOB-11) ----


@contextmanager
def _after_the_first_commit(step):
    """The write's first commit goes through, then `step()` runs (another request,
    between the commit and the write's read-back); later commits pass through."""
    pending = [step]

    async def commit(self):
        await _REAL_COMMIT(self)
        if pending:
            await pending.pop()()

    with patch.object(AsyncSession, "commit", commit):
        yield pending


@pytest.fixture
async def configurable_device(sessions, device_template):
    """A device whose driver can configure, with one config version and one successful
    dry-run job of that version (the source a promote reads)."""
    (device,) = await _add(sessions, _device(device_template.id))
    (version,) = await _add(
        sessions,
        DeviceConfigVersion(
            device_id=device.id,
            version_number=1,
            connection_type="Management",
            config={"vlan": 100},
            created_by=uuid.UUID(ADMIN["sub"]),
        ),
    )
    (dry_run,) = await _add(
        sessions,
        DeviceConfigApplyJob(
            device_id=device.id,
            version_id=version.id,
            scheduled_for=datetime.now(timezone.utc),
            dry_run=True,
            status="success",
            created_by=uuid.UUID(ADMIN["sub"]),
        ),
    )
    return device, version, dry_run


def _config_write(write: str, device, version, dry_run) -> tuple[str, dict]:
    if write == "config version create":
        return f"/devices/{device.id}/config-versions", {"config": {"vlan": 200}}
    if write == "config version restore":
        return f"/devices/{device.id}/config-versions/{version.id}/restore", {}
    if write == "schedule":
        when = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        return f"/devices/{device.id}/config-versions/{version.id}/schedule", {
            "scheduled_for": when
        }
    return f"/apply-jobs/{dry_run.id}/confirm", {}


# Each config write and the answer for a device deleted before its commit: the route's
# own unknown-device refusal, or, for the promote, whose source job is deleted with its
# device, the route's unknown-job refusal.
CONFIG_WRITES = {
    "config version create": (404, {"detail": "Device not found"}),
    "config version restore": (404, {"detail": "Device not found"}),
    "schedule": (404, {"detail": "Device not found"}),
    "promote": (404, {"detail": "Apply job not found"}),
}


@pytest.mark.parametrize("write", list(CONFIG_WRITES))
async def test_a_device_deleted_before_a_config_write_commits_answers_its_not_found(
    client, sessions, configurable_device, write
):
    """The device is deleted by another request after the write read it: the foreign
    key refuses the insert at the commit and the answer is the route's not-found 404,
    never a 500; nothing is stored (the delete took the device's versions and jobs)."""
    device, version, dry_run = configurable_device
    url, body = _config_write(write, device, version, dry_run)
    with (
        patch(
            "app.routers.device_configs.find_blocking_reservations_for_device",
            new=AsyncMock(return_value=[]),
        ),
        _before_the_first_commit(lambda: _delete_row(sessions, Device, device.id)) as pending,
    ):
        resp = await client.post(url, json=body)

    assert pending == []
    assert (resp.status_code, resp.json()) == CONFIG_WRITES[write]
    assert await _count(sessions, DeviceConfigVersion) == 0
    assert await _count(sessions, DeviceConfigApplyJob) == 0


@pytest.mark.parametrize("write", ["config version", "apply job"])
async def test_a_config_write_refused_for_another_reason_propagates(
    sessions, configurable_device, write
):
    """Only a foreign-key refusal (SQLSTATE 23503) is a deleted device: any other
    refusal at the commit propagates (a 500), and nothing is stored."""
    device, version, _ = configurable_device
    refusal = _refusal("23514")
    async with sessions() as db:
        with _commit_refused(refusal), pytest.raises(IntegrityError) as raised:
            if write == "config version":
                new = DeviceConfigVersion(
                    device_id=device.id,
                    connection_type="Management",
                    config={"vlan": 300},
                    created_by=uuid.UUID(ADMIN["sub"]),
                )
                await device_configs._commit_new_version(db, device.id, new)
            else:
                db.add(
                    DeviceConfigApplyJob(
                        device_id=device.id,
                        version_id=version.id,
                        scheduled_for=datetime.now(timezone.utc) + timedelta(hours=1),
                        created_by=uuid.UUID(ADMIN["sub"]),
                    )
                )
                await apply_jobs._commit_new_job(db, HTTPException(status_code=404))
    assert raised.value is refusal
    assert await _count(sessions, DeviceConfigVersion) == 1
    assert await _count(sessions, DeviceConfigApplyJob) == 1


# ---- the device group bulk add (INV-GRP-5, INV-GRP-6) ----


@contextmanager
def _before_the_existence_check_of(device_id, step):
    """The bulk add awaits `step()` once, just before its membership check for
    `device_id`; that check's query flushes the rows added before it."""
    done: list[bool] = []

    async def execute(self, statement, *args, **kwargs):
        if (
            not done
            and isinstance(statement, Select)
            and DeviceGroupDevice.__table__ in statement.get_final_froms()
            and str(device_id.hex) in str(statement.compile(compile_kwargs={"literal_binds": True}))
        ):
            done.append(True)
            await step()
        return await _REAL_EXECUTE(self, statement, *args, **kwargs)

    with patch.object(AsyncSession, "execute", execute):
        yield done


@pytest.mark.parametrize("where", ["commit", "flush"])
async def test_a_device_deleted_before_the_bulk_add_writes_answers_422_naming_it(
    client, sessions, device_template, where
):
    """A requested device deleted by another request after the bulk add resolved it:
    the foreign key refuses the membership row at the commit, or at the flush the next
    membership check makes, and the answer is the documented unknown-device 422 naming
    it; nothing is added (INV-GRP-5)."""
    first, second = await _add(sessions, _device(device_template.id), _device(device_template.id))
    (group,) = await _add(sessions, DeviceGroup(name=f"grp-{uuid.uuid4().hex[:8]}"))
    step = lambda: _delete_row(sessions, Device, first.id)  # noqa: E731
    # By its commit the bulk add has written (the "No Pool" removal), and SQLite's one
    # writer lock keeps a second connection out until then: the refusal at the commit
    # is made by refusing the commit after the delete, as the database would.
    guard = (
        _commit_refused(_refusal("23503"), step)
        if where == "commit"
        else _before_the_existence_check_of(second.id, step)
    )
    with guard as hooked:
        resp = await client.post(
            f"/device-groups/{group.id}/devices/bulk",
            json={"device_ids": [str(first.id), str(second.id)]},
        )

    assert hooked == [True]
    assert (resp.status_code, resp.json()) == (422, {"detail": f"Devices not found: {first.id}"})
    assert (
        await _count(sessions, DeviceGroupDevice, DeviceGroupDevice.device_group_id == group.id)
        == 0
    )


async def test_a_group_deleted_before_the_bulk_add_commits_answers_404(
    client, sessions, device_template
):
    (device,) = await _add(sessions, _device(device_template.id))
    (group,) = await _add(sessions, DeviceGroup(name=f"grp-{uuid.uuid4().hex[:8]}"))
    step = lambda: _delete_row(sessions, DeviceGroup, group.id)  # noqa: E731
    with _commit_refused(_refusal("23503"), step):
        resp = await client.post(
            f"/device-groups/{group.id}/devices/bulk", json={"device_ids": [str(device.id)]}
        )
    assert (resp.status_code, resp.json()) == (404, {"detail": "Device group not found"})
    assert await _count(sessions, DeviceGroupDevice) == 0


async def test_a_bulk_add_refused_for_another_reason_propagates(sessions, device_template):
    """Only 23505 is a duplicate (recounted) and 23503 a deleted device or group; any
    other refusal propagates, and nothing is added."""
    (device,) = await _add(sessions, _device(device_template.id))
    (group,) = await _add(sessions, DeviceGroup(name=f"grp-{uuid.uuid4().hex[:8]}"))
    refusal = _refusal("23514")
    async with sessions() as db:
        with _commit_refused(refusal), pytest.raises(IntegrityError) as raised:
            await device_group_service.bulk_add_devices(db, group.id, [device.id])
    assert raised.value is refusal
    assert await _count(sessions, DeviceGroupDevice) == 0


# ---- a create's read-back after its commit (INV-DEV-1, INV-PORT-3) ----


def _create_write(write: str, device, port_template, device_template) -> tuple[str, dict]:
    if write == "device create":
        return "/devices", {
            "name": "dev-late",
            "template_id": str(device_template.id),
            "topology_type": "PHYSICAL",
            "field_data": {},
        }
    body = {"template_id": str(port_template.id), "field_data": {}}
    if write == "port create":
        return f"/devices/{device.id}/ports", {**body, "name": "eth0"}
    return f"/devices/{device.id}/ports/bulk", {
        **body,
        "name_prefix": "eth",
        "starting_index": 0,
        "instances": 3,
    }


@pytest.mark.parametrize("write", ["device create", "port create", "port bulk create"])
async def test_a_row_deleted_between_the_create_commit_and_its_read_back_answers_404(
    client, sessions, device_template, device_with_port_template, write
):
    """Another request deletes the device right after the create committed (for a port,
    its device's delete cascades to the port): the read-back finds no row and the
    answer is the unknown device's 404, not a 500."""
    device, port_template = device_with_port_template
    url, body = _create_write(write, device, port_template, device_template)

    async def delete_the_device():
        async with sessions() as s:
            target = device.id if write != "device create" else None
            if target is None:
                target = (
                    await s.execute(select(Device.id).where(Device.name == "dev-late"))
                ).scalar_one()
            await s.execute(delete(Device).where(Device.id == target))
            await s.commit()

    with _after_the_first_commit(delete_the_device) as pending:
        resp = await client.post(url, json=body)

    assert pending == []
    assert (resp.status_code, resp.json()) == (404, DEVICE_NOT_FOUND)
    assert await _count(sessions, Port) == 0


async def test_a_port_deleted_between_the_update_commit_and_its_read_back_answers_404(
    client, sessions, device_with_port_template
):
    device, port_template = device_with_port_template
    (port,) = await _add(
        sessions,
        Port(name="eth0", device_id=device.id, template_id=port_template.id, field_data={}),
    )
    with (
        patch.object(port_service, "assert_port_uncabled", new=AsyncMock(return_value=None)),
        _after_the_first_commit(lambda: _delete_row(sessions, Device, device.id)) as pending,
    ):
        resp = await client.put(f"/ports/{port.id}", json={"name": "eth9"})
    assert pending == []
    assert (resp.status_code, resp.json()) == (404, {"detail": "Port not found"})


# ---- an update whose own row is deleted before or after its commit ----


async def _updatable(sessions, resource: str, device_template):
    """(model, row id, url, body, the resource's 404 detail)."""
    if resource == "template":
        (row,) = await _add(sessions, _template("port"))
        return (
            DeviceTemplate,
            row.id,
            f"/templates/{row.id}",
            {"description": "x"},
            ("Template not found"),
        )
    if resource == "hypervisor":
        (row,) = await _add(sessions, _hypervisor())
        return (
            Hypervisor,
            row.id,
            f"/hypervisors/{row.id}",
            {"name": "hv-renamed"},
            ("Hypervisor not found"),
        )
    if resource == "device":
        (row,) = await _add(sessions, _device(device_template.id))
        return Device, row.id, f"/devices/{row.id}", {"name": "dev-renamed"}, "Device not found"
    if resource == "device group":
        (row,) = await _add(sessions, DeviceGroup(name=f"grp-{uuid.uuid4().hex[:8]}"))
        return (
            DeviceGroup,
            row.id,
            f"/device-groups/{row.id}",
            {"name": "grp-renamed"},
            ("Device group not found"),
        )
    (row,) = await _add(sessions, _driver())
    return (
        DriverPackage,
        row.id,
        f"/drivers/{row.id}",
        {"description": "x"},
        ("Driver package not found"),
    )


UPDATABLE = ["template", "hypervisor", "device", "device group", "driver"]


@pytest.mark.parametrize("when", ["before the commit", "after the commit"])
@pytest.mark.parametrize("resource", UPDATABLE)
async def test_a_row_deleted_before_or_after_its_update_commits_answers_404(
    client, sessions, device_template, resource, when
):
    """Another request deletes the row the PUT read: before the commit the UPDATE
    changes no row (SQLAlchemy's StaleDataError), after it the read-back finds none;
    either way the answer is the resource's own 404, never a 500, as a port update
    answers (INV-PORT-7)."""
    model, row_id, url, body, detail = await _updatable(sessions, resource, device_template)
    step = lambda: _delete_row(sessions, model, row_id)  # noqa: E731
    guard = (
        _before_the_first_commit(step)
        if when == "before the commit"
        else _after_the_first_commit(step)
    )
    with guard as pending:
        resp = await client.put(url, json=body)
    assert pending == []
    assert (resp.status_code, resp.json()) == (404, {"detail": detail})
    assert await _count(sessions, model, model.id == row_id) == 0


@pytest.mark.parametrize("when", ["before the commit", "after the commit"])
async def test_a_device_deleted_around_its_import_update_is_a_rejected_row(
    client, sessions, device_template, when
):
    """Another request deletes the device an import row matched: the row is rejected
    with the unknown device's detail, as a create row whose device is gone is, never
    reported as an update of a device that does not exist; the next row is judged on
    its own (INV-BULK-7, INV-BULK-12)."""
    gone, kept = await _add(sessions, _device(device_template.id), _device(device_template.id))
    rows = [
        {"name": d.name, "template_name": device_template.name, "status": "OFFLINE"}
        for d in (gone, kept)
    ]
    step = lambda: _delete_row(sessions, Device, gone.id)  # noqa: E731
    guard = (
        _before_the_first_commit(step)
        if when == "before the commit"
        else _after_the_first_commit(step)
    )
    with guard as pending:
        resp = await client.post(
            "/devices/import",
            params={"format": "json"},
            files={"file": ("d.json", json.dumps(rows).encode(), "application/json")},
        )
    assert pending == []
    assert resp.status_code == 200, resp.text
    assert [(r["identity"], r["action"], r["reason"]) for r in resp.json()["rows"]] == [
        (gone.name, "reject", "Device not found"),
        (kept.name, "update", None),
    ]
    assert await _count(sessions, Device, Device.id == gone.id) == 0
    assert await _count(sessions, Device, Device.status == DeviceStatus.OFFLINE) == 1


@pytest.mark.parametrize("through", ["route", "import"])
async def test_a_device_deleted_between_an_updates_two_reads_is_the_unknown_device(
    client, sessions, device_template, through
):
    """An update that carries `field_data` reads the device and then its template. The
    device is deleted between the two: the second read must flush no change of the
    device, or the lost row surfaces there, outside the update's own handling, as a 500
    on the route and as a refusal by the database in an import row."""
    (gone,) = await _add(sessions, _device(device_template.id))
    real = inventory_service.get_device

    async def read_then_delete(db, device_id):
        device = await real(db, device_id)
        await _delete_row(sessions, Device, gone.id)
        return device

    with patch.object(inventory_service, "get_device", read_then_delete):
        if through == "route":
            resp = await client.put(f"/devices/{gone.id}", json={"field_data": {}})
            assert (resp.status_code, resp.json()) == (404, DEVICE_NOT_FOUND)
        else:
            row = {"name": gone.name, "template_name": device_template.name, "field_data": {}}
            resp = await client.post(
                "/devices/import",
                params={"format": "json"},
                files={"file": ("d.json", json.dumps([row]).encode(), "application/json")},
            )
            assert resp.status_code == 200, resp.text
            assert [(r["action"], r["reason"]) for r in resp.json()["rows"]] == [
                ("reject", "Device not found")
            ]
    assert await _count(sessions, Device) == 0


@pytest.mark.parametrize("when", ["before the commit", "after the commit"])
async def test_a_template_deleted_around_its_import_update_is_a_rejected_row(
    client, sessions, when
):
    """The same for the template an import row matched, which was reported as an update
    whatever `update_template` answered (issue #2397, INV-BULK-7, INV-BULK-30)."""
    gone, kept = await _add(sessions, _template("port"), _template("port"))
    rows = [{"name": t.name, "description": "new"} for t in (gone, kept)]
    step = lambda: _delete_row(sessions, DeviceTemplate, gone.id)  # noqa: E731
    guard = (
        _before_the_first_commit(step)
        if when == "before the commit"
        else _after_the_first_commit(step)
    )
    with guard as pending:
        resp = await client.post(
            "/templates/import",
            params={"format": "json"},
            files={"file": ("t.json", json.dumps(rows).encode(), "application/json")},
        )
    assert pending == []
    assert resp.status_code == 200, resp.text
    assert [(r["identity"], r["action"], r["reason"]) for r in resp.json()["rows"]] == [
        (gone.name, "reject", "Template not found"),
        (kept.name, "update", None),
    ]
    assert await _count(sessions, DeviceTemplate, DeviceTemplate.id == gone.id) == 0
    assert await _count(sessions, DeviceTemplate, DeviceTemplate.description == "new") == 1


# ---- every other read-back after a commit (CFG-VER-5, CFG-JOB-7, CFG-JOB-12, ...) ----


@pytest.mark.parametrize("write", list(CONFIG_WRITES))
async def test_a_device_deleted_between_a_config_write_commit_and_its_read_back_answers_404(
    client, sessions, configurable_device, write
):
    """The write committed, then another request deleted the device, which took the
    new version or job with it (ON DELETE CASCADE): the read-back finds no row and the
    answer is the route's not-found 404, the same one a device deleted before the
    commit gets, never a 500."""
    device, version, dry_run = configurable_device
    url, body = _config_write(write, device, version, dry_run)
    with (
        patch(
            "app.routers.device_configs.find_blocking_reservations_for_device",
            new=AsyncMock(return_value=[]),
        ),
        _after_the_first_commit(lambda: _delete_row(sessions, Device, device.id)) as pending,
    ):
        resp = await client.post(url, json=body)

    assert pending == []
    assert (resp.status_code, resp.json()) == CONFIG_WRITES[write]
    assert await _count(sessions, DeviceConfigVersion) == 0
    assert await _count(sessions, DeviceConfigApplyJob) == 0


def _upload_stored(key: str, data: bytes, content_type: str = "") -> None:
    return None


async def _post_create(client, sessions, created: str):
    """POST one create; (model, the name it stores, the resource's 404 detail)."""
    name = f"{created.replace(' ', '-')}-{uuid.uuid4().hex[:8]}"
    if created == "template":
        resp = await client.post(
            "/templates",
            json={
                "name": name,
                "template_type": "port",
                "sections": [{"name": "Port", "fields": []}],
            },
        )
        return resp, DeviceTemplate, name, "Template not found"
    if created == "hypervisor":
        with patch.object(hypervisor_service, "validate_secret_exists", new=AsyncMock()):
            resp = await client.post(
                "/hypervisors",
                json={
                    "name": name,
                    "endpoint": "https://hv.example",
                    "hypervisor_type": "proxmox",
                    "secret_id": str(uuid.uuid4()),
                },
            )
        return resp, Hypervisor, name, "Hypervisor not found"
    if created == "device group":
        resp = await client.post("/device-groups", json={"name": name})
        return resp, DeviceGroup, name, "Device group not found"
    with (
        patch.object(driver_service, "upload_object", new=_upload_stored),
        patch.object(driver_service, "delete_object", new=_upload_stored),
    ):
        resp = await client.post(
            "/drivers",
            data={"name": name, "connection_type": "Management"},
            files={"file": ("d.zip", b"PK\x03\x04driver", "application/zip")},
        )
    return resp, DriverPackage, name, "Driver package not found"


CREATED = ["template", "hypervisor", "device group", "driver"]


@pytest.mark.parametrize("created", CREATED)
async def test_a_row_deleted_between_its_create_commit_and_its_read_back_answers_404(
    client, sessions, created
):
    """Another request deletes the row right after the create committed it: the
    read-back finds none and the answer is the resource's own 404, never a 500."""
    model = {
        "template": DeviceTemplate,
        "hypervisor": Hypervisor,
        "device group": DeviceGroup,
        "driver": DriverPackage,
    }[created]

    async def delete_what_was_created():
        async with sessions() as s:
            await s.execute(delete(model))
            await s.commit()

    with _after_the_first_commit(delete_what_was_created) as pending:
        resp, model, _, detail = await _post_create(client, sessions, created)
    assert pending == []
    assert (resp.status_code, resp.json()) == (404, {"detail": detail})
    assert await _count(sessions, model) == 0


@pytest.mark.parametrize("when", ["before the commit", "after the commit"])
async def test_a_device_deleted_around_its_internal_status_write_answers_404(
    client, sessions, device_template, when
):
    """The internal status write read the device, and another request deleted it
    before or after the write's commit: the UPDATE changes no row (StaleDataError),
    or the read-back finds none; either way the answer is the unknown device's 404
    (INV-STATUS-5), never a 500."""
    (device,) = await _add(sessions, _device(device_template.id))
    step = lambda: _delete_row(sessions, Device, device.id)  # noqa: E731
    guard = (
        _before_the_first_commit(step)
        if when == "before the commit"
        else _after_the_first_commit(step)
    )
    with guard as pending:
        resp = await client.post(
            f"/devices/{device.id}/status",
            headers={"X-Internal-Token": "test-token"},
            json={"status": "RESERVED"},
        )
    assert pending == []
    assert (resp.status_code, resp.json()) == (404, DEVICE_NOT_FOUND)
    assert await _count(sessions, Device, Device.id == device.id) == 0


async def test_a_job_deleted_between_its_claim_and_the_read_back_is_not_fired(
    sessions, configurable_device
):
    """The scheduler claimed a due job, then another request deleted its device, which
    took the job with it: the read-back finds no job, so nothing is fired, no outcome
    is written, and the scheduler raises nothing (no crash write, no crash log)."""
    device, version, _ = configurable_device
    (job,) = await _add(
        sessions,
        DeviceConfigApplyJob(
            device_id=device.id,
            version_id=version.id,
            scheduled_for=datetime.now(timezone.utc) - timedelta(seconds=1),
            created_by=uuid.UUID(ADMIN["sub"]),
        ),
    )
    upstream = AsyncMock()
    async with sessions() as db:
        claimed = await db.get(DeviceConfigApplyJob, job.id)
        with _after_the_first_commit(lambda: _delete_row(sessions, Device, device.id)) as pending:
            await apply_scheduler.fire_job(db, claimed, upstream)
    assert pending == []
    assert upstream.mock_calls == []
    assert await _count(sessions, DeviceConfigApplyJob) == 0


# ---- a device deleted before its "No Pool" membership is written (INV-DEV-4) ----


@contextmanager
def _before_the_no_pool_lookup(step):
    """The write awaits `step()` once, just before it looks up the "No Pool" group."""
    real = device_group_service.get_no_pool_group
    pending = [step]

    async def lookup(db):
        if pending:
            await pending.pop()()
        return await real(db)

    with patch.object(device_group_service, "get_no_pool_group", lookup):
        yield pending


@pytest.fixture
async def no_pool(sessions):
    (group,) = await _add(sessions, DeviceGroup(name="No Pool"))
    return group


async def _post_device_create(client, sessions, create: str, device_template):
    """POST a device create or a dynamic instance create; (response, template id)."""
    if create == "device create":
        resp = await client.post(
            "/devices",
            json={
                "name": f"dev-{uuid.uuid4().hex[:8]}",
                "template_id": str(device_template.id),
                "topology_type": "PHYSICAL",
                "field_data": {},
            },
        )
        return resp
    return await client.post(
        "/devices/internal",
        headers={"X-Internal-Token": "test-token"},
        json={
            "template_id": str(device_template.id),
            "reservation_id": str(uuid.uuid4()),
            "field_data": {},
        },
    )


@pytest.fixture
async def dynamic_template(sessions, hypervisor):
    return await _commit_a_dynamic_template(sessions, hypervisor.id)


@pytest.mark.parametrize("create", ["device create", "dynamic instance create"])
async def test_a_device_deleted_before_its_no_pool_membership_answers_404(
    client, sessions, no_pool, device_template, dynamic_template, create
):
    """The create committed the device, then another request deleted it before the
    "No Pool" membership was written: the foreign key refuses the membership
    (SQLSTATE 23503), its rollback expires the device the session held, and the
    read-back that follows finds no row; the answer is the unknown device's 404,
    never a 500, and nothing is stored."""
    template = device_template if create == "device create" else dynamic_template

    async def delete_the_new_device():
        async with sessions() as s:
            await s.execute(delete(Device).where(Device.template_id == template.id))
            await s.commit()

    with _before_the_no_pool_lookup(delete_the_new_device) as pending:
        resp = await _post_device_create(client, sessions, create, template)

    assert pending == []
    assert (resp.status_code, resp.json()) == (404, DEVICE_NOT_FOUND)
    assert await _count(sessions, Device, Device.template_id == template.id) == 0
    assert await _count(sessions, DeviceGroupDevice) == 0


@pytest.mark.parametrize("create", ["device create", "dynamic instance create"])
async def test_a_device_create_joins_no_pool_and_answers_the_stored_row(
    client, sessions, no_pool, device_template, dynamic_template, create
):
    """The control: with nothing deleted, the create answers 201 with the stored row
    and the device is a member of "No Pool" (INV-DEV-4, INV-DYN-6)."""
    template = device_template if create == "device create" else dynamic_template
    resp = await _post_device_create(client, sessions, create, template)
    assert resp.status_code == 201
    body = resp.json()
    assert body["template_id"] == str(template.id)
    assert body["created_at"] is not None
    members = DeviceGroupDevice.device_id == uuid.UUID(body["id"])
    assert await _count(sessions, DeviceGroupDevice, members) == 1


# ---- only a unique violation is a taken name or an existing membership ----


async def _refusable_write(sessions, write: str, device_template):
    """Seed what `write` needs and return it as a coroutine function: the service
    function (or the startup seed) whose first commit the caller's guard refuses."""
    if write == "device group create":
        return lambda: _in_session(
            sessions, lambda db: device_group_service.create_device_group(db, "grp-x", None)
        )
    if write == "device group update":
        (group,) = await _add(sessions, DeviceGroup(name=f"grp-{uuid.uuid4().hex[:8]}"))

        async def update(db):
            stored = await db.get(DeviceGroup, group.id)
            await device_group_service.update_device_group(
                db, stored, DeviceGroupUpdate(description="x")
            )

        return lambda: _in_session(sessions, update)
    if write == "driver create":
        return lambda: _in_session(
            sessions,
            lambda db: driver_service.create_driver(
                db, "drv-x", None, "Management", "d.zip", b"PK\x03\x04x", "admin", 1024
            ),
        )
    if write == "driver update":
        (driver,) = await _add(sessions, _driver())
        return lambda: _in_session(
            sessions, lambda db: driver_service.update_driver(db, driver.id, "drv-renamed", None)
        )
    if write == "no pool membership":
        await _add(sessions, DeviceGroup(name="No Pool"))
        (device,) = await _add(sessions, _device(device_template.id))
        return lambda: _in_session(
            sessions, lambda db: device_group_service.add_device_to_no_pool(db, device.id)
        )
    if write == "user group grant":
        (group,) = await _add(sessions, DeviceGroup(name=f"grp-{uuid.uuid4().hex[:8]}"))
        return lambda: _in_session(
            sessions,
            lambda db: device_group_service.bulk_add_user_groups(db, group.id, [uuid.uuid4()]),
        )

    async def seed():
        with patch.object(main_module, "AsyncSessionLocal", sessions):
            await main_module._seed_no_pool()

    return seed


async def _in_session(sessions, write):
    async with sessions() as db:
        return await write(db)


REFUSABLE = [
    "device group create",
    "device group update",
    "driver create",
    "driver update",
    "no pool membership",
    "user group grant",
    "no pool seed",
]


@pytest.mark.parametrize("write", REFUSABLE)
async def test_a_refusal_that_is_not_a_unique_violation_is_never_answered_as_one(
    sessions, device_template, write
):
    """A refusal of another class (here 23514) is not a taken name, an existing
    membership, or a concurrent duplicate: it propagates as raised (a 500 on a route),
    never the duplicate answer (issue #1829)."""
    refusal = _refusal("23514")
    run = await _refusable_write(sessions, write, device_template)
    with (
        patch.object(driver_service, "upload_object", new=_upload_stored),
        patch.object(driver_service, "delete_object", new=_upload_stored),
        _commit_refused(refusal) as done,
        pytest.raises(IntegrityError) as raised,
    ):
        await run()
    assert done == [True]
    assert raised.value is refusal


@pytest.mark.parametrize("write", REFUSABLE)
async def test_a_unique_violation_keeps_its_documented_answer(sessions, device_template, write):
    """The other half: a unique violation (23505) still answers what it always did, a
    taken name's 409, or, for a membership, a grant, and the startup seed, nothing
    raised at all."""
    run = await _refusable_write(sessions, write, device_template)
    with (
        patch.object(driver_service, "upload_object", new=_upload_stored),
        patch.object(driver_service, "delete_object", new=_upload_stored),
        _commit_refused(_refusal("23505")) as done,
    ):
        if write in ("no pool membership", "user group grant", "no pool seed"):
            await run()
        else:
            with pytest.raises(HTTPException) as refused:
                await run()
            assert refused.value.status_code == 409
            assert refused.value.detail.endswith("already exists")
    assert done == [True]


@pytest.mark.parametrize("where", ["commit", "flush"])
async def test_a_group_deleted_before_the_grant_add_writes_answers_404(client, sessions, where):
    """The group is deleted by another request after the grant add read it: the
    foreign key refuses the grant row at the commit, or at the flush the next grant
    check makes, and the answer is the unknown group's 404, never a duplicate's
    recount; nothing is added (INV-GRP-6)."""
    (group,) = await _add(sessions, DeviceGroup(name=f"grp-{uuid.uuid4().hex[:8]}"))
    first, second = uuid.uuid4(), uuid.uuid4()
    step = lambda: _delete_row(sessions, DeviceGroup, group.id)  # noqa: E731
    guard = (
        _commit_refused(_refusal("23503"), step)
        if where == "commit"
        else _before_the_grant_check_of(second, step)
    )
    with guard as hooked:
        resp = await client.post(
            f"/device-groups/{group.id}/permissions/bulk",
            json={"user_group_ids": [str(first), str(second)]},
        )
    assert hooked == [True]
    assert (resp.status_code, resp.json()) == (404, {"detail": "Device group not found"})
    assert await _count(sessions, DeviceGroupPermission) == 0


@contextmanager
def _before_the_grant_check_of(user_group_id, step):
    """The grant add awaits `step()` once, just before its existence check for
    `user_group_id`; that check's query flushes the rows added before it."""
    done: list[bool] = []

    async def execute(self, statement, *args, **kwargs):
        if (
            not done
            and isinstance(statement, Select)
            and DeviceGroupPermission.__table__ in statement.get_final_froms()
            and str(user_group_id.hex)
            in str(statement.compile(compile_kwargs={"literal_binds": True}))
        ):
            done.append(True)
            await step()
        return await _REAL_EXECUTE(self, statement, *args, **kwargs)

    with patch.object(AsyncSession, "execute", execute):
        yield done
