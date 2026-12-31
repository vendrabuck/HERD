"""Postgres-live proof that a delete and a write overlapping on a reference answer that
reference's documented refusal, in either order, never a 500 (issue #1829, INV-TPL-19,
INV-HYP-7, INV-DEV-11, INV-PORT-3, INV-PORT-7).

SQLite shares one connection between sessions and checks a foreign key without
waiting for another transaction, so neither the refusal of a real concurrent write
nor the wait on a row lock happens there the way it does here. Through the real
routes (and the dynamic instance create's service function), with each request's
session on its own Postgres connection, each race is sequenced at a fixed point: the
other side's row is committed from another connection just before the delete's
DELETE statement, or the referenced row is deleted just before the write's commit (a
device create's insert).
The pairs, one per foreign key that can refuse:

- template delete and device create (`devices.template_id`): a device committed after
  the delete's counts makes the delete answer 409 `... devices still reference it`
  and keeps the template, and the retry once the device is gone answers 204; a
  template deleted after the create read it makes the create answer 409 `Device
  violates a database constraint`;
- template delete and dynamic instance create: an instance create holding the
  template `FOR SHARE` makes the delete wait for it and then answer the devices 409;
- template delete and port create, and port bulk create (`ports.template_id`): a port
  committed after the counts makes the delete answer 409 `... ports still reference
  it`; a template deleted after the write read it makes the write answer 409 `Port
  violates a database constraint` and store no port;
- hypervisor delete and dynamic template create (`device_templates.hypervisor_id`): a
  template committed after the count makes the delete answer 409 and keeps the
  hypervisor, and the retry once it is gone answers 204; a hypervisor deleted before
  the create's insert makes the create answer 422;
- device delete and port create, port bulk create, and port update (`ports.device_id`,
  ON DELETE CASCADE): a device deleted after the write read it makes a create answer
  its unknown-device 404 and an update the unknown port's 404; a port committed first
  is removed with its device, whose delete answers 204;
- device delete and config version create or restore, schedule, and dry-run confirm:
  the route's 404 (`Device not found`, or `Apply job not found` for the confirm, whose
  source job goes with the device);
- device or group delete and group bulk add (`device_group_devices`): the 422 naming
  the device, or the group's 404. On PostgreSQL the refusal comes at the flush the
  "No Pool" lookup makes; a flushed membership row holds its device and group until
  the commit, so a delete then waits instead.

And the same-row overlaps: a device deleted between a device create, a port create or
bulk create, or a port update and its read-back answers 404; a template, hypervisor,
device, device group, or driver deleted before or after its PUT commits answers that
resource's 404, and so does a device update that carries `field_data`, by the route or
an import row, whose device is deleted between its read of the device and its read of
the template, or whose UPDATE waits on that delete; and an import row whose template is
deleted before, while, or after its update is written is rejected with the template's 404
detail, in a dry run too. So does every other read-back after
a commit: a config version create or restore, a schedule, or a dry-run confirm whose
device is deleted (the route's 404), a template, hypervisor, device group, or driver
deleted after its create committed, and a device deleted before or after an internal
status write commits; a device deleted after a device or dynamic instance create commits it
in "No Pool" answers 404, and before that commit no delete finds it (a "No Pool" group is
made for the test); a job
whose device is deleted after the scheduler's claim is not fired.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). Each test runs in a scratch schema of its own (issue #2245), so
the running stack's outbox relay never sees the activity events of its config versions.
Used-ledger scoping (docs/specs/TESTING.md, issue #819): every named row a test writes
carries a random tag in its name, but for the "No Pool" group it makes; a foreign
template, device, port, and hypervisor are seeded; every template, device, port,
hypervisor, and driver the test does not own is snapshotted before and after it and
must be unchanged.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device, DeviceStatus
from app.models.device_config_apply_job import DeviceConfigApplyJob
from app.models.device_config_version import DeviceConfigVersion
from app.models.device_group import DeviceGroup, DeviceGroupDevice
from app.models.driver_package import DriverPackage
from app.models.hypervisor import Hypervisor
from app.models.port import Port
from app.models.template import DeviceTemplate
from app.services import apply_scheduler, device_group_service, inventory_service, port_service
from herd_common.enums import TopologyType
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.sql.dml import Delete

_PG = pg_live_target()
PG_DSN = _PG.dsn

ADMIN = {"sub": "00000000-0000-0000-0000-00000000a004", "role": "admin", "username": "pg"}
# How long a blocked request is given to prove it is blocked.
BLOCK_SECONDS = 0.5

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

TEMPLATE_DEVICES = {"detail": "Cannot delete template: devices still reference it"}
TEMPLATE_PORTS = {"detail": "Cannot delete template: ports still reference it"}
HYPERVISOR_IN_USE = {"detail": "Cannot delete hypervisor: templates still reference it"}
DEVICE_REFUSED = {"detail": "Device violates a database constraint"}
PORT_REFUSED = {"detail": "Port violates a database constraint"}

_REAL_EXECUTE = AsyncSession.execute
_REAL_COMMIT = AsyncSession.commit


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def session_factory():
    async with scratch_schema(PG_DSN, Base.metadata, "reference_overlap") as schema:
        engine = create_async_engine(
            PG_DSN, connect_args={"server_settings": {"search_path": schema}}
        )
        await assert_connected_schema(engine, schema)
        yield async_sessionmaker(engine, expire_on_commit=False)
        await engine.dispose()


@pytest.fixture
def tag() -> str:
    return uuid.uuid4().hex[:10]


@pytest.fixture
async def client(session_factory):
    async def pg_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = pg_db
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    transport = httpx.ASGITransport(app=app)
    with (
        patch("app.routers.devices.assert_device_deletable", new=AsyncMock(return_value=None)),
        patch.object(port_service, "assert_port_uncabled", new=AsyncMock(return_value=None)),
    ):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    app.dependency_overrides.clear()


async def _foreign_snapshot(session_factory, tag: str) -> dict:
    async with session_factory() as s:
        templates = await s.execute(
            select(DeviceTemplate.id, DeviceTemplate.name, DeviceTemplate.hypervisor_id).where(
                ~DeviceTemplate.name.contains(tag)
            )
        )
        devices = await s.execute(
            select(Device.id, Device.name, Device.template_id).where(~Device.name.contains(tag))
        )
        ports = await s.execute(
            select(Port.id, Port.name, Port.device_id, Port.template_id).where(
                ~Port.name.contains(tag)
            )
        )
        hypervisors = await s.execute(
            select(Hypervisor.id, Hypervisor.name).where(~Hypervisor.name.contains(tag))
        )
        drivers = await s.execute(
            select(DriverPackage.id, DriverPackage.name).where(~DriverPackage.name.contains(tag))
        )
        return {
            "templates": {r[0]: tuple(r[1:]) for r in templates},
            "devices": {r[0]: tuple(r[1:]) for r in devices},
            "ports": {r[0]: tuple(r[1:]) for r in ports},
            "hypervisors": {r[0]: tuple(r[1:]) for r in hypervisors},
            "drivers": {r[0]: tuple(r[1:]) for r in drivers},
        }


def _driver(tag: str, connection_type: str = "Management") -> DriverPackage:
    key = uuid.uuid4().hex[:8]
    return DriverPackage(
        name=f"pg-live-ref-drv-{tag}-{key}",
        connection_type=connection_type,
        filename="d.zip",
        storage_key=f"pg-live-ref-{tag}-{key}/d.zip",
        size_bytes=1,
        sha256="0" * 64,
        uploaded_by="pg",
    )


def _template(tag: str, template_type: str, **kw) -> DeviceTemplate:
    return DeviceTemplate(
        name=f"pg-live-ref-tpl-{tag}-{uuid.uuid4().hex[:8]}",
        template_type=template_type,
        vendor="V",
        model="M",
        sections=[],
        **kw,
    )


def _device(tag: str, template_id, **kw) -> Device:
    return Device(
        name=f"pg-live-ref-dev-{tag}-{uuid.uuid4().hex[:8]}",
        template_id=template_id,
        topology_type=kw.pop("topology_type", TopologyType.PHYSICAL),
        status=kw.pop("status", DeviceStatus.AVAILABLE),
        field_data={},
        **kw,
    )


def _port(tag: str, device_id, template_id) -> Port:
    return Port(
        name=f"pg-live-ref-port-{tag}-{uuid.uuid4().hex[:8]}",
        device_id=device_id,
        template_id=template_id,
        field_data={},
    )


def _hypervisor(tag: str) -> Hypervisor:
    return Hypervisor(
        name=f"pg-live-ref-hv-{tag}-{uuid.uuid4().hex[:8]}",
        endpoint="https://hv.example",
        hypervisor_type="proxmox",
        secret_id=uuid.uuid4(),
    )


async def _add(session_factory, *rows):
    async with session_factory() as s:
        for row in rows:
            s.add(row)
            await s.flush()
        await s.commit()
    return rows


async def _delete_row(session_factory, model, row_id) -> None:
    async with session_factory() as s:
        await s.execute(delete(model).where(model.id == row_id))
        await s.commit()


async def _count(session_factory, model, *where) -> int:
    async with session_factory() as s:
        return (await s.execute(select(func.count()).select_from(model).where(*where))).scalar()


@pytest.fixture
async def ledger(session_factory, tag):
    """A foreign hypervisor, dynamic and device templates, a device, and a port;
    every row not of this test is snapshotted and compared after."""
    foreign = uuid.uuid4().hex[:10]
    (hv,) = await _add(session_factory, _hypervisor(foreign))
    (drv, hv_drv) = await _add(session_factory, _driver(foreign), _driver(foreign, "Hypervisor"))
    (dev_tpl, port_tpl, _dyn) = await _add(
        session_factory,
        _template(foreign, "device", driver_id=drv.id),
        _template(foreign, "port"),
        _template(foreign, "dynamic", driver_id=hv_drv.id, hypervisor_id=hv.id),
    )
    (device,) = await _add(session_factory, _device(foreign, dev_tpl.id))
    await _add(session_factory, _port(foreign, device.id, port_tpl.id))
    before = await _foreign_snapshot(session_factory, tag)
    assert all(before.values())
    yield
    assert await _foreign_snapshot(session_factory, tag) == before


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


@contextmanager
def _before_the_first_flush(step):
    """The device create awaits `step()` once, after its reads and checks and just before
    the statement that inserts its device."""
    pending = [step]
    real = AsyncSession.flush

    async def flush(self, *args, **kwargs):
        if pending:
            await pending.pop()()
        await real(self, *args, **kwargs)

    with patch.object(AsyncSession, "flush", flush):
        yield pending


@pytest.fixture
async def device_template(session_factory, tag, ledger):
    (driver,) = await _add(session_factory, _driver(tag))
    (template,) = await _add(session_factory, _template(tag, "device", driver_id=driver.id))
    return template


@pytest.fixture
async def device_and_port_template(session_factory, tag, device_template):
    (device,) = await _add(session_factory, _device(tag, device_template.id))
    (port_template,) = await _add(session_factory, _template(tag, "port"))
    return device, port_template


# ---- template delete and device create ----


async def test_a_device_committed_after_the_counts_makes_the_template_delete_answer_409(
    client, session_factory, tag, device_template
):
    added: list = []

    async def commit_a_device():
        added.extend(await _add(session_factory, _device(tag, device_template.id)))

    with _before_delete_of("device_templates", commit_a_device) as done:
        refused = await client.delete(f"/templates/{device_template.id}")

    assert done == [True]
    assert (refused.status_code, refused.json()) == (409, TEMPLATE_DEVICES)
    assert (await client.get(f"/templates/{device_template.id}")).status_code == 200

    await _delete_row(session_factory, Device, added[0].id)
    assert (await client.delete(f"/templates/{device_template.id}")).status_code == 204
    assert (
        await _count(session_factory, DeviceTemplate, DeviceTemplate.id == device_template.id) == 0
    )


async def test_a_template_deleted_after_the_device_create_read_it_answers_409(
    client, session_factory, tag, device_template
):
    step = lambda: _delete_row(session_factory, DeviceTemplate, device_template.id)  # noqa: E731
    name = f"pg-live-ref-dev-{tag}-late"
    with _before_the_first_flush(step) as pending:
        refused = await client.post(
            "/devices",
            json={
                "name": name,
                "template_id": str(device_template.id),
                "topology_type": "PHYSICAL",
                "field_data": {},
            },
        )
    assert pending == []
    assert (refused.status_code, refused.json()) == (409, DEVICE_REFUSED)
    assert await _count(session_factory, Device, Device.name == name) == 0


async def test_an_open_instance_create_makes_the_template_delete_wait_then_answer_409(
    session_factory, client, tag, ledger
):
    """The dynamic instance create reads its template FOR SHARE and holds it until its
    insert commits: the delete's DELETE waits for that commit, then the foreign key
    refuses it, and the answer is the devices 409, not a 500."""
    (hv,) = await _add(session_factory, _hypervisor(tag))
    (driver,) = await _add(session_factory, _driver(tag, "Hypervisor"))
    (template,) = await _add(
        session_factory, _template(tag, "dynamic", driver_id=driver.id, hypervisor_id=hv.id)
    )
    reached, release = asyncio.Event(), asyncio.Event()

    async def create_instance():
        async with session_factory() as db:
            real_commit = db.commit

            async def held_commit():
                await db.flush()
                reached.set()
                await release.wait()
                await real_commit()

            db.commit = held_commit
            return await inventory_service.create_dynamic_instance_device(
                db, template.id, uuid.uuid4(), name=f"pg-live-ref-dev-{tag}-instance"
            )

    create_task = asyncio.create_task(create_instance())
    await asyncio.wait_for(reached.wait(), timeout=10)
    delete_task = asyncio.create_task(client.delete(f"/templates/{template.id}"))
    await asyncio.sleep(BLOCK_SECONDS)
    assert not delete_task.done(), "the delete did not wait for the instance create"
    release.set()
    instance, refused = await asyncio.wait_for(asyncio.gather(create_task, delete_task), timeout=20)

    assert instance.template_id == template.id
    assert (refused.status_code, refused.json()) == (409, TEMPLATE_DEVICES)
    assert await _count(session_factory, DeviceTemplate, DeviceTemplate.id == template.id) == 1


# ---- template delete and port create, port bulk create ----


def _port_write(write: str, device_id, template_id, tag: str):
    body = {"template_id": str(template_id), "field_data": {}}
    if write == "create":
        return f"/devices/{device_id}/ports", {**body, "name": f"pg-live-ref-port-{tag}-one"}
    return f"/devices/{device_id}/ports/bulk", {
        **body,
        "name_prefix": f"pg-live-ref-port-{tag}-",
        "starting_index": 0,
        "instances": 3,
    }


async def test_a_port_committed_after_the_counts_makes_the_template_delete_answer_409(
    client, session_factory, tag, device_and_port_template
):
    device, port_template = device_and_port_template
    added: list = []

    async def commit_a_port():
        added.extend(await _add(session_factory, _port(tag, device.id, port_template.id)))

    with _before_delete_of("device_templates", commit_a_port) as done:
        refused = await client.delete(f"/templates/{port_template.id}")

    assert done == [True]
    assert (refused.status_code, refused.json()) == (409, TEMPLATE_PORTS)
    assert (await client.get(f"/templates/{port_template.id}")).status_code == 200

    await _delete_row(session_factory, Port, added[0].id)
    assert (await client.delete(f"/templates/{port_template.id}")).status_code == 204


@pytest.mark.parametrize("write", ["create", "bulk create"])
@pytest.mark.parametrize("deleted", ["port template", "device"])
async def test_a_reference_deleted_after_the_port_write_read_it_answers_its_refusal(
    client, session_factory, tag, device_and_port_template, write, deleted
):
    device, port_template = device_and_port_template
    model, row_id = (
        (DeviceTemplate, port_template.id) if deleted == "port template" else (Device, device.id)
    )
    url, body = _port_write(write, device.id, port_template.id, tag)
    with _before_the_first_commit(lambda: _delete_row(session_factory, model, row_id)) as pending:
        refused = await client.post(url, json=body)

    assert pending == []
    if deleted == "device":
        # The create's own unknown-device refusal (issue #1829).
        assert (refused.status_code, refused.json()) == (404, {"detail": "Device not found"})
    else:
        assert (refused.status_code, refused.json()) == (409, PORT_REFUSED)
    assert await _count(session_factory, Port, Port.name.contains(tag)) == 0


@pytest.mark.parametrize("write", ["create", "bulk create"])
async def test_ports_committed_before_the_device_delete_go_with_their_device(
    client, session_factory, tag, device_and_port_template, write
):
    device, port_template = device_and_port_template
    url, body = _port_write(write, device.id, port_template.id, tag)
    assert (await client.post(url, json=body)).status_code == 201

    assert (await client.delete(f"/devices/{device.id}")).status_code == 204
    assert await _count(session_factory, Port, Port.device_id == device.id) == 0


# ---- device delete and port update ----


@pytest.mark.parametrize(
    "body", [{"name": "renamed"}, {"field_data": {}}], ids=["rename", "nothing changed"]
)
async def test_a_device_deleted_after_the_port_update_read_its_port_answers_404(
    client, session_factory, tag, device_and_port_template, body
):
    device, port_template = device_and_port_template
    (port,) = await _add(session_factory, _port(tag, device.id, port_template.id))
    if "name" in body:
        body = {"name": f"pg-live-ref-port-{tag}-renamed"}
    step = lambda: _delete_row(session_factory, Device, device.id)  # noqa: E731
    with _before_the_first_commit(step) as pending:
        resp = await client.put(f"/ports/{port.id}", json=body)

    assert pending == []
    assert (resp.status_code, resp.json()) == (404, {"detail": "Port not found"})
    assert await _count(session_factory, Port, Port.id == port.id) == 0


async def test_a_port_update_committed_before_the_device_delete_goes_with_its_device(
    client, session_factory, tag, device_and_port_template
):
    device, port_template = device_and_port_template
    (port,) = await _add(session_factory, _port(tag, device.id, port_template.id))
    renamed = await client.put(f"/ports/{port.id}", json={"name": f"pg-live-ref-port-{tag}-r"})
    assert renamed.status_code == 200

    assert (await client.delete(f"/devices/{device.id}")).status_code == 204
    assert await _count(session_factory, Port, Port.id == port.id) == 0


# ---- hypervisor delete and dynamic template create ----


async def test_a_template_committed_after_the_count_makes_the_hypervisor_delete_answer_409(
    client, session_factory, tag, ledger
):
    (hv,) = await _add(session_factory, _hypervisor(tag))
    (driver,) = await _add(session_factory, _driver(tag, "Hypervisor"))
    added: list = []

    async def commit_a_template():
        added.extend(
            await _add(
                session_factory,
                _template(tag, "dynamic", driver_id=driver.id, hypervisor_id=hv.id),
            )
        )

    with _before_delete_of("hypervisors", commit_a_template) as done:
        refused = await client.delete(f"/hypervisors/{hv.id}")

    assert done == [True]
    assert (refused.status_code, refused.json()) == (409, HYPERVISOR_IN_USE)
    assert await _count(session_factory, Hypervisor, Hypervisor.id == hv.id) == 1

    await _delete_row(session_factory, DeviceTemplate, added[0].id)
    assert (await client.delete(f"/hypervisors/{hv.id}")).status_code == 204
    assert await _count(session_factory, Hypervisor, Hypervisor.id == hv.id) == 0


async def test_a_hypervisor_deleted_before_the_template_create_inserts_answers_422(
    client, session_factory, tag, ledger
):
    (hv,) = await _add(session_factory, _hypervisor(tag))
    (driver,) = await _add(session_factory, _driver(tag, "Hypervisor"))
    name = f"pg-live-ref-tpl-{tag}-late"
    step = lambda: _delete_row(session_factory, Hypervisor, hv.id)  # noqa: E731
    with _before_the_first_commit(step) as pending:
        refused = await client.post(
            "/templates",
            json={
                "name": name,
                "template_type": "dynamic",
                "driver_id": str(driver.id),
                "hypervisor_id": str(hv.id),
                "sections": [{"name": "Instance", "fields": []}],
            },
        )
    assert pending == []
    assert (refused.status_code, refused.json()) == (
        422,
        {"detail": "Referenced hypervisor or driver does not exist"},
    )
    assert await _count(session_factory, DeviceTemplate, DeviceTemplate.name == name) == 0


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
async def configurable_device(session_factory, tag, device_template):
    """A device of this test whose driver can configure, with one config version and
    one successful dry-run job of it (the source a promote reads); both go with the
    device. The activity events of the versions a test writes on it (issue #1945) are
    deleted after the test, also when the test deleted the device itself."""
    (device,) = await _add(session_factory, _device(tag, device_template.id))
    (version,) = await _add(
        session_factory,
        DeviceConfigVersion(
            device_id=device.id,
            version_number=1,
            connection_type="Management",
            config={"vlan": 100},
            created_by=uuid.UUID(ADMIN["sub"]),
        ),
    )
    (dry_run,) = await _add(
        session_factory,
        DeviceConfigApplyJob(
            device_id=device.id,
            version_id=version.id,
            scheduled_for=datetime.now(timezone.utc) - timedelta(days=1),
            dry_run=True,
            status="success",
            created_by=uuid.UUID(ADMIN["sub"]),
        ),
    )
    return device, version, dry_run


CONFIG_WRITES = {
    "config version create": (404, {"detail": "Device not found"}),
    "config version restore": (404, {"detail": "Device not found"}),
    "schedule": (404, {"detail": "Device not found"}),
    "promote": (404, {"detail": "Apply job not found"}),
}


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


@pytest.mark.parametrize("write", list(CONFIG_WRITES))
async def test_a_device_deleted_before_a_config_write_commits_answers_its_not_found(
    client, session_factory, configurable_device, write
):
    device, version, dry_run = configurable_device
    url, body = _config_write(write, device, version, dry_run)
    with (
        patch(
            "app.routers.device_configs.find_blocking_reservations_for_device",
            new=AsyncMock(return_value=[]),
        ),
        _before_the_first_commit(
            lambda: _delete_row(session_factory, Device, device.id)
        ) as pending,
    ):
        resp = await client.post(url, json=body)

    assert pending == []
    assert (resp.status_code, resp.json()) == CONFIG_WRITES[write]
    mine = DeviceConfigVersion.device_id == device.id
    assert await _count(session_factory, DeviceConfigVersion, mine) == 0
    jobs = DeviceConfigApplyJob.device_id == device.id
    assert await _count(session_factory, DeviceConfigApplyJob, jobs) == 0


# ---- the device group bulk add (INV-GRP-5) ----


@pytest.fixture
async def group(session_factory, tag, ledger):
    (row,) = await _add(session_factory, DeviceGroup(name=f"pg-live-ref-grp-{tag}"))
    try:
        yield row
    finally:
        await _delete_row(session_factory, DeviceGroup, row.id)


@contextmanager
def _before_the_no_pool_lookup(step):
    """The bulk add awaits `step()` once, just before it looks up the "No Pool" group;
    that query flushes the membership rows added before it."""
    real = device_group_service.get_no_pool_group
    pending = [step]

    async def lookup(db):
        if pending:
            await pending.pop()()
        return await real(db)

    with patch.object(device_group_service, "get_no_pool_group", lookup):
        yield pending


@pytest.mark.parametrize("deleted", ["device", "group"])
async def test_a_reference_deleted_before_the_bulk_add_writes_answers_its_refusal(
    client, session_factory, tag, device_template, group, deleted
):
    """A requested device, or the group, deleted by another request after the bulk add
    read them: the foreign key refuses the membership row when the next query flushes
    it, and the answer is the unknown-device 422 naming it, or the unknown group's
    404; nothing is added. (On PostgreSQL the refusal comes at that flush: once a row
    is flushed it holds its device and group against a delete until the commit.)"""
    (device,) = await _add(session_factory, _device(tag, device_template.id))
    model, row_id = (Device, device.id) if deleted == "device" else (DeviceGroup, group.id)
    with _before_the_no_pool_lookup(lambda: _delete_row(session_factory, model, row_id)) as pending:
        resp = await client.post(
            f"/device-groups/{group.id}/devices/bulk", json={"device_ids": [str(device.id)]}
        )

    assert pending == []
    if deleted == "device":
        expected = (422, {"detail": f"Devices not found: {device.id}"})
    else:
        expected = (404, {"detail": "Device group not found"})
    assert (resp.status_code, resp.json()) == expected
    members = DeviceGroupDevice.device_id == device.id
    assert await _count(session_factory, DeviceGroupDevice, members) == 0


# ---- a create's read-back after its commit (INV-DEV-1, INV-PORT-3, INV-PORT-7) ----


@pytest.mark.parametrize("write", ["device create", "port create", "port bulk create"])
async def test_a_device_deleted_between_the_create_commit_and_its_read_back_answers_404(
    client, session_factory, tag, device_template, device_and_port_template, write
):
    device, port_template = device_and_port_template
    name = f"pg-live-ref-dev-{tag}-late"
    if write == "device create":
        url, body = (
            "/devices",
            {
                "name": name,
                "template_id": str(device_template.id),
                "topology_type": "PHYSICAL",
                "field_data": {},
            },
        )
    else:
        url, body = _port_write(
            "create" if write == "port create" else "bulk create", device.id, port_template.id, tag
        )

    async def delete_the_device():
        async with session_factory() as s:
            where = Device.name == name if write == "device create" else Device.id == device.id
            await s.execute(delete(Device).where(where))
            await s.commit()

    with _after_the_first_commit(delete_the_device) as pending:
        resp = await client.post(url, json=body)

    assert pending == []
    assert (resp.status_code, resp.json()) == (404, {"detail": "Device not found"})
    assert await _count(session_factory, Port, Port.name.contains(tag)) == 0


async def test_a_device_deleted_between_the_port_update_commit_and_its_read_back_answers_404(
    client, session_factory, tag, device_and_port_template
):
    device, port_template = device_and_port_template
    (port,) = await _add(session_factory, _port(tag, device.id, port_template.id))
    step = lambda: _delete_row(session_factory, Device, device.id)  # noqa: E731
    with _after_the_first_commit(step) as pending:
        resp = await client.put(f"/ports/{port.id}", json={"name": f"pg-live-ref-port-{tag}-r"})
    assert pending == []
    assert (resp.status_code, resp.json()) == (404, {"detail": "Port not found"})


# ---- an update whose own row is deleted before or after its commit ----


async def _updatable(session_factory, tag, resource: str, device_template):
    """(model, row id, url, body, the resource's 404 detail); every name carries the tag."""
    renamed = f"pg-live-ref-{tag}-renamed"
    if resource == "template":
        (row,) = await _add(session_factory, _template(tag, "port"))
        return (
            DeviceTemplate,
            row.id,
            f"/templates/{row.id}",
            {"description": "x"},
            ("Template not found"),
        )
    if resource == "hypervisor":
        (row,) = await _add(session_factory, _hypervisor(tag))
        return (
            Hypervisor,
            row.id,
            f"/hypervisors/{row.id}",
            {"name": renamed},
            ("Hypervisor not found"),
        )
    if resource == "device":
        (row,) = await _add(session_factory, _device(tag, device_template.id))
        return Device, row.id, f"/devices/{row.id}", {"name": renamed}, "Device not found"
    if resource == "device group":
        (row,) = await _add(session_factory, DeviceGroup(name=f"pg-live-ref-grp-{tag}"))
        return (
            DeviceGroup,
            row.id,
            f"/device-groups/{row.id}",
            {"name": renamed},
            ("Device group not found"),
        )
    (row,) = await _add(session_factory, _driver(tag))
    return (
        DriverPackage,
        row.id,
        f"/drivers/{row.id}",
        {"description": "x"},
        ("Driver package not found"),
    )


@pytest.mark.parametrize("when", ["before the commit", "after the commit"])
@pytest.mark.parametrize("resource", ["template", "hypervisor", "device", "device group", "driver"])
async def test_a_row_deleted_before_or_after_its_update_commits_answers_404(
    client, session_factory, tag, device_template, resource, when
):
    model, row_id, url, body, detail = await _updatable(
        session_factory, tag, resource, device_template
    )
    step = lambda: _delete_row(session_factory, model, row_id)  # noqa: E731
    guard = (
        _before_the_first_commit(step)
        if when == "before the commit"
        else _after_the_first_commit(step)
    )
    try:
        with guard as pending:
            resp = await client.put(url, json=body)
        assert pending == []
        assert (resp.status_code, resp.json()) == (404, {"detail": detail})
        assert await _count(session_factory, model, model.id == row_id) == 0
    finally:
        await _delete_row(session_factory, model, row_id)


@pytest.mark.parametrize("delete_commits", ["before the second read", "while the update waits"])
@pytest.mark.parametrize("through", ["route", "import"])
async def test_a_device_deleted_between_an_updates_two_reads_is_the_unknown_device(
    client, session_factory, tag, device_template, through, delete_commits
):
    """An update that carries `field_data` reads the device, then its template. The
    delete runs between the two and commits at once, or holds the row until the UPDATE
    waits on it."""
    (gone,) = await _add(session_factory, _device(tag, device_template.id))
    real = inventory_service.get_device
    held: list[asyncio.Task] = []

    async def commit_later(deleting):
        await asyncio.sleep(BLOCK_SECONDS)
        await deleting.commit()
        await deleting.close()

    async def read_then_delete(db, device_id):
        device = await real(db, device_id)
        if delete_commits == "before the second read":
            await _delete_row(session_factory, Device, gone.id)
        else:
            deleting = session_factory()
            await deleting.execute(delete(Device).where(Device.id == gone.id))
            held.append(asyncio.create_task(commit_later(deleting)))
        return device

    with patch.object(inventory_service, "get_device", read_then_delete):
        if through == "route":
            resp = await client.put(f"/devices/{gone.id}", json={"field_data": {}})
            assert (resp.status_code, resp.json()) == (404, {"detail": "Device not found"})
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
    await asyncio.gather(*held)
    assert await _count(session_factory, Device, Device.id == gone.id) == 0


@pytest.mark.parametrize(
    "delete_commits, dry_run",
    [
        ("before the update", False),
        ("before the update", True),
        ("while the update waits", False),
        ("while the update waits", True),
        # Not in a dry run, which holds the updated row until it ends: the delete waits.
        ("after the update commits", False),
    ],
)
async def test_a_template_deleted_around_its_import_update_is_a_rejected_row(
    client, session_factory, tag, ledger, delete_commits, dry_run
):
    """Another connection deletes the template an import row matched: the row is rejected,
    never reported as an update of a template that does not exist, and the next row is
    judged on its own (issue #2397, INV-BULK-30)."""
    gone, kept = await _add(session_factory, _template(tag, "port"), _template(tag, "port"))
    held: list[asyncio.Task] = []

    async def commit_later(deleting):
        await asyncio.sleep(BLOCK_SECONDS)
        await deleting.commit()
        await deleting.close()

    async def step():
        if delete_commits == "while the update waits":
            deleting = session_factory()
            await deleting.execute(delete(DeviceTemplate).where(DeviceTemplate.id == gone.id))
            held.append(asyncio.create_task(commit_later(deleting)))
        else:
            await _delete_row(session_factory, DeviceTemplate, gone.id)

    guard = (
        _after_the_first_commit(step)
        if delete_commits == "after the update commits"
        else _before_the_first_commit(step)
    )
    rows = [{"name": t.name, "description": "new"} for t in (gone, kept)]
    with guard as pending:
        resp = await client.post(
            "/templates/import",
            params={"format": "json", "dry_run": "true" if dry_run else "false"},
            files={"file": ("t.json", json.dumps(rows).encode(), "application/json")},
        )
    await asyncio.gather(*held)
    assert pending == []
    assert resp.status_code == 200, resp.text
    assert [(r["identity"], r["action"], r["reason"]) for r in resp.json()["rows"]] == [
        (gone.name, "reject", "Template not found"),
        (kept.name, "update", None),
    ]
    assert await _count(session_factory, DeviceTemplate, DeviceTemplate.id == gone.id) == 0
    written = [DeviceTemplate.id == kept.id, DeviceTemplate.description == "new"]
    assert await _count(session_factory, DeviceTemplate, *written) == (0 if dry_run else 1)


# ---- every other read-back after a commit (CFG-VER-5, CFG-JOB-7, CFG-JOB-12, ...) ----


@pytest.mark.parametrize("write", list(CONFIG_WRITES))
async def test_a_device_deleted_between_a_config_write_commit_and_its_read_back_answers_404(
    client, session_factory, configurable_device, write
):
    device, version, dry_run = configurable_device
    url, body = _config_write(write, device, version, dry_run)
    with (
        patch(
            "app.routers.device_configs.find_blocking_reservations_for_device",
            new=AsyncMock(return_value=[]),
        ),
        _after_the_first_commit(lambda: _delete_row(session_factory, Device, device.id)) as pending,
    ):
        resp = await client.post(url, json=body)

    assert pending == []
    assert (resp.status_code, resp.json()) == CONFIG_WRITES[write]
    mine = DeviceConfigVersion.device_id == device.id
    assert await _count(session_factory, DeviceConfigVersion, mine) == 0
    jobs = DeviceConfigApplyJob.device_id == device.id
    assert await _count(session_factory, DeviceConfigApplyJob, jobs) == 0


def _no_storage(*_args, **_kwargs) -> None:
    return None


async def _post_create(client, created: str, name: str):
    """POST one create named `name`; (response, model, the resource's 404 detail)."""
    if created == "template":
        resp = await client.post(
            "/templates",
            json={
                "name": name,
                "template_type": "port",
                "sections": [{"name": "Port", "fields": []}],
            },
        )
        return resp, DeviceTemplate, "Template not found"
    if created == "hypervisor":
        with patch("app.services.hypervisor_service.validate_secret_exists", new=AsyncMock()):
            resp = await client.post(
                "/hypervisors",
                json={
                    "name": name,
                    "endpoint": "https://hv.example",
                    "hypervisor_type": "proxmox",
                    "secret_id": str(uuid.uuid4()),
                },
            )
        return resp, Hypervisor, "Hypervisor not found"
    if created == "device group":
        resp = await client.post("/device-groups", json={"name": name})
        return resp, DeviceGroup, "Device group not found"
    with (
        patch("app.services.driver_service.upload_object", new=_no_storage),
        patch("app.services.driver_service.delete_object", new=_no_storage),
    ):
        resp = await client.post(
            "/drivers",
            data={"name": name, "connection_type": "Management"},
            files={"file": ("d.zip", b"PK\x03\x04driver", "application/zip")},
        )
    return resp, DriverPackage, "Driver package not found"


@pytest.mark.parametrize("created", ["template", "hypervisor", "device group", "driver"])
async def test_a_row_deleted_between_its_create_commit_and_its_read_back_answers_404(
    client, session_factory, tag, ledger, created
):
    model = {
        "template": DeviceTemplate,
        "hypervisor": Hypervisor,
        "device group": DeviceGroup,
        "driver": DriverPackage,
    }[created]
    name = f"pg-live-ref-{tag}-created"

    async def delete_what_was_created():
        async with session_factory() as s:
            await s.execute(delete(model).where(model.name == name))
            await s.commit()

    try:
        with _after_the_first_commit(delete_what_was_created) as pending:
            resp, _, detail = await _post_create(client, created, name)
        assert pending == []
        assert (resp.status_code, resp.json()) == (404, {"detail": detail})
        assert await _count(session_factory, model, model.name == name) == 0
    finally:
        await delete_what_was_created()


@pytest.mark.parametrize("when", ["before the commit", "after the commit"])
async def test_a_device_deleted_around_its_internal_status_write_answers_404(
    client, session_factory, tag, device_template, when
):
    (device,) = await _add(session_factory, _device(tag, device_template.id))
    step = lambda: _delete_row(session_factory, Device, device.id)  # noqa: E731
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
    assert (resp.status_code, resp.json()) == (404, {"detail": "Device not found"})
    assert await _count(session_factory, Device, Device.id == device.id) == 0


async def test_a_job_deleted_between_its_claim_and_the_read_back_is_not_fired(
    session_factory, configurable_device
):
    device, version, _ = configurable_device
    (job,) = await _add(
        session_factory,
        DeviceConfigApplyJob(
            device_id=device.id,
            version_id=version.id,
            # Not due: no live scheduler would claim it; fire_job does not look.
            scheduled_for=datetime.now(timezone.utc) + timedelta(days=1),
            created_by=uuid.UUID(ADMIN["sub"]),
        ),
    )
    upstream = AsyncMock()
    async with session_factory() as db:
        claimed = await db.get(DeviceConfigApplyJob, job.id)
        step = lambda: _delete_row(session_factory, Device, device.id)  # noqa: E731
        with _after_the_first_commit(step) as pending:
            await apply_scheduler.fire_job(db, claimed, upstream)
    assert pending == []
    assert upstream.mock_calls == []
    assert (
        await _count(session_factory, DeviceConfigApplyJob, DeviceConfigApplyJob.id == job.id) == 0
    )


# ---- a device deleted while its create is under way (INV-DEV-4, INV-DYN-6) ----


@pytest.fixture
async def no_pool(session_factory, ledger):
    """The "No Pool" group the database holds, or, when it holds none, one made for
    this test and deleted after it."""
    async with session_factory() as s:
        held = (
            await s.execute(select(DeviceGroup).where(DeviceGroup.name == "No Pool"))
        ).scalar_one_or_none()
    if held is not None:
        yield held
        return
    (made,) = await _add(session_factory, DeviceGroup(name="No Pool"))
    try:
        yield made
    finally:
        await _delete_row(session_factory, DeviceGroup, made.id)


@pytest.mark.parametrize("when", ["before the commit", "after the commit"])
@pytest.mark.parametrize("create", ["device create", "dynamic instance create"])
async def test_a_device_deleted_before_its_create_commits_or_after_it(
    client, session_factory, tag, device_template, no_pool, create, when
):
    """Before the commit another connection cannot see the device: its delete changes
    nothing, and the create answers the device, stored in "No Pool". After the commit the
    delete takes the device and its membership, the read-back finds no row, and the answer
    is the unknown device's 404, never a 500."""
    if create == "device create":
        template = device_template
        url = "/devices"
        body = {
            "name": f"pg-live-ref-dev-{tag}-pooled",
            "template_id": str(template.id),
            "topology_type": "PHYSICAL",
            "field_data": {},
        }
    else:
        (hv,) = await _add(session_factory, _hypervisor(tag))
        (hv_driver,) = await _add(session_factory, _driver(tag, "Hypervisor"))
        (template,) = await _add(
            session_factory,
            _template(tag, "dynamic", driver_id=hv_driver.id, hypervisor_id=hv.id),
        )
        url = "/devices/internal"
        body = {
            "template_id": str(template.id),
            "reservation_id": str(uuid.uuid4()),
            "field_data": {},
        }

    deleted: list[int] = []

    async def delete_the_new_device():
        async with session_factory() as s:
            result = await s.execute(delete(Device).where(Device.template_id == template.id))
            deleted.append(result.rowcount)
            await s.commit()

    before = when == "before the commit"
    at = _before_the_first_commit if before else _after_the_first_commit
    with at(delete_the_new_device):
        resp = await client.post(url, json=body, headers={"X-Internal-Token": "test-token"})

    assert deleted == [0 if before else 1]
    members = DeviceGroupDevice.device_group_id == no_pool.id
    if before:
        assert resp.status_code == 201
        assert await _count(session_factory, DeviceGroupDevice, members) == 1
        await _delete_row(session_factory, Device, uuid.UUID(resp.json()["id"]))
        return
    assert (resp.status_code, resp.json()) == (404, {"detail": "Device not found"})
    assert await _count(session_factory, DeviceGroupDevice, members) == 0
    assert await _count(session_factory, Device, Device.template_id == template.id) == 0
