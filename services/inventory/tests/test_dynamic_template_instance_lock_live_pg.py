"""Postgres-live proof that a dynamic template update with sections and an instance
create are serialized on the template row (INV-TPL-31).

`template_service.update_template` reads a dynamic template's row `FOR UPDATE` before
it counts the template's instance devices, and `create_dynamic_instance_device` reads
it `FOR SHARE` before it validates the instance's `field_data` and copies the
template's defaults in. On a real Postgres:

- an instance create that has read the template and not yet committed makes an update
  that does not keep a password field wait; once the create commits, the update counts
  its row and is refused with the INV-TPL-31 text, and the template is unchanged;
- an update that has read the template and not yet committed makes an instance create
  wait; once the update commits, the create validates against the updated sections and
  stores the new field set (the new password field's default), never the old one;
- a create with a generated name whose first name is taken reads the row `FOR SHARE`
  again after the refused insert rolls back, so an update that took the row in between
  is the one it validates against;
- an update that waited for the row judges the sections the row holds once it has the
  lock, not the ones it read before: an update that adds a password field commits
  while a second update, which drops that field, waits, and the second is refused
  while an instance exists.

The same row lock serializes a change of a dynamic template's driver or hypervisor with
an instance create (INV-TPL-33), each case for both fields:

- an instance create that has read the template and not yet committed makes the change
  wait; once the create commits, the change counts its row and is refused with that
  field's text, and the template keeps its driver and hypervisor;
- a change that has read the template and not yet committed makes an instance create
  wait; the change commits first, with no instance beside it, and the create follows;
- a change that waited for the row judges the value the row holds once it has the lock:
  an allowed change of the driver or hypervisor commits while an instance create and a
  second update, which names the value the first one replaced, wait in that order; the
  create commits an instance, and the second update, a change against the stored value,
  is refused, so the template keeps the first change.

Each transaction is held open at that point by a third session that holds an
uncommitted row under the unique name the held transaction writes next (a device name
for the create, a template name for the update), so its write waits on that row until
the third session rolls back. A step that must wait goes on only once Postgres reports
the backend waiting on a lock (`pg_stat_activity`), so no step depends on timing.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). Used-ledger scoping (docs/specs/TESTING.md, issue #819): every
row this suite writes carries a random tag in its name; a foreign dynamic template with
an instance device and a foreign device template with a device are seeded under another
tag; every template and device it does not own is snapshotted (name, sections or
template and `field_data`, `updated_at`) before and after each test and must be
unchanged; its own and its seeded rows are deleted in a finally each. The recipe cases
also seed their own two Hypervisor-type drivers and two hypervisors, and a foreign
dynamic template with an instance on a foreign driver and hypervisor; templates are
snapshotted with their driver and hypervisor, and drivers and hypervisors not of the
test are snapshotted too.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from app.models.device import Device, DeviceStatus
from app.models.driver_package import DriverPackage
from app.models.hypervisor import Hypervisor
from app.models.template import DeviceTemplate
from app.schemas.template import TemplateUpdate
from app.services.inventory_service import (
    create_dynamic_instance_device,
    generated_device_name,
)
from app.services.template_service import (
    DRIVER_IN_USE_DETAIL,
    HYPERVISOR_IN_USE_DETAIL,
    PASSWORD_FIELD_IN_USE_DETAIL,
    update_template,
)
from fastapi import HTTPException
from herd_common.enums import TopologyType
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

# The unit-suite conftest sets DB_SCHEMA="", so the mapped tables carry no schema;
# the live database keeps them under "inventory".
_CONNECT_ARGS = {"server_settings": {"search_path": "inventory"}}

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


def _field(key, field_type="password", **extra):
    return {"key": key, "label": key, "type": field_type, **extra}


# The stored sections: a password field `pw` with a default, and a text field.
OLD_SECTIONS = [
    {"name": "Access", "fields": [_field("pw", default="old-default"), _field("image", "string")]}
]
# The update: `pw` renamed to `pin`, with another default. INV-TPL-31 refuses it while
# an instance device of the template exists.
NEW_SECTIONS = [
    {"name": "Access", "fields": [_field("pin", default="new-default"), _field("image", "string")]}
]
# NEW_SECTIONS as the update stores them (the schema's defaults filled in).
NEW_STORED = [section.model_dump() for section in TemplateUpdate(sections=NEW_SECTIONS).sections]
RECIPE_FIELDS = {"mgmt": "10.0.0.9"}


@pytest.fixture
async def session_factory():
    engine = create_async_engine(PG_DSN, connect_args=_CONNECT_ARGS)
    await assert_connected_schema(engine, "inventory")
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def tag() -> str:
    return uuid.uuid4().hex[:10]


async def _foreign_snapshot(session_factory, tag: str) -> dict:
    async with session_factory() as s:
        templates = await s.execute(
            select(
                DeviceTemplate.id,
                DeviceTemplate.name,
                DeviceTemplate.sections,
                DeviceTemplate.driver_id,
                DeviceTemplate.hypervisor_id,
                DeviceTemplate.updated_at,
            ).where(~DeviceTemplate.name.contains(tag))
        )
        devices = await s.execute(
            select(
                Device.id, Device.name, Device.template_id, Device.field_data, Device.updated_at
            ).where(~Device.name.contains(tag))
        )
        drivers = await s.execute(
            select(DriverPackage.id, DriverPackage.name, DriverPackage.updated_at).where(
                ~DriverPackage.name.contains(tag)
            )
        )
        hypervisors = await s.execute(
            select(Hypervisor.id, Hypervisor.name, Hypervisor.updated_at).where(
                ~Hypervisor.name.contains(tag)
            )
        )
        return {
            "templates": {row[0]: tuple(row[1:]) for row in templates},
            "devices": {row[0]: tuple(row[1:]) for row in devices},
            "drivers": {row[0]: tuple(row[1:]) for row in drivers},
            "hypervisors": {row[0]: tuple(row[1:]) for row in hypervisors},
        }


async def _delete_named(session_factory, name_part: str) -> None:
    async with session_factory() as s:
        await s.execute(delete(Device).where(Device.name.contains(name_part)))
        await s.execute(delete(DeviceTemplate).where(DeviceTemplate.name.contains(name_part)))
        await s.commit()


async def _seed(s, tag: str) -> dict[str, uuid.UUID]:
    """A dynamic template with OLD_SECTIONS and no instance, and a device template;
    returns their ids."""
    dynamic = DeviceTemplate(
        name=f"pg-live-dyn-{tag}",
        vendor="V",
        model="M",
        template_type="dynamic",
        sections=OLD_SECTIONS,
    )
    device = DeviceTemplate(name=f"pg-live-dev-{tag}", vendor="V", model="M", sections=[])
    s.add_all([dynamic, device])
    await s.flush()
    return {"dynamic": dynamic.id, "device": device.id}


@pytest.fixture
async def lab(session_factory, tag):
    """This test's two templates, and a foreign dynamic template with an instance
    device and a foreign device template with a device; every template and device not
    of this test is snapshotted, and this test's are deleted."""
    foreign_tag = uuid.uuid4().hex[:10]
    async with session_factory() as s:
        own = await _seed(s, tag)
        foreign = await _seed(s, foreign_tag)
        s.add_all(
            [
                Device(
                    name=f"pg-live-foreign-instance-{foreign_tag}",
                    template_id=foreign["dynamic"],
                    topology_type=TopologyType.CLOUD,
                    status=DeviceStatus.RESERVED,
                    field_data={"pw": "foreign-secret", "mgmt": "10.9.9.9"},
                ),
                Device(
                    name=f"pg-live-foreign-device-{foreign_tag}",
                    template_id=foreign["device"],
                    topology_type=TopologyType.PHYSICAL,
                    status=DeviceStatus.AVAILABLE,
                    field_data={},
                ),
            ]
        )
        await s.commit()
    try:
        before = await _foreign_snapshot(session_factory, tag)
        assert {foreign["dynamic"], foreign["device"]} <= set(before["templates"])
        try:
            yield own
        finally:
            await _delete_named(session_factory, tag)
            assert await _foreign_snapshot(session_factory, tag) == before
    finally:
        await _delete_named(session_factory, foreign_tag)


@pytest.fixture
async def started(lab):
    """The tasks a test starts; each is awaited before the test's rows are deleted, so a
    test that fails while one is waiting leaves no row behind."""
    tasks: list[asyncio.Task] = []
    yield tasks
    await asyncio.gather(*tasks, return_exceptions=True)


async def _backend_pid(s) -> int:
    return (await s.execute(text("SELECT pg_backend_pid()"))).scalar_one()


async def _wait_until_blocked(session_factory, pid: int) -> None:
    """Return once backend `pid` waits on a lock. Each read is its own transaction, since
    a transaction keeps the first `pg_stat_activity` it reads."""
    for _ in range(2000):
        async with session_factory() as s:
            waiting = (
                await s.execute(
                    text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"),
                    {"pid": pid},
                )
            ).scalar_one_or_none()
        if waiting == "Lock":
            return
        await asyncio.sleep(0.005)
    pytest.fail(f"backend {pid} never waited on a lock")


async def _create(
    session_factory, template_id, name, pid_box: asyncio.Future, reservation_id=None
) -> tuple[str, dict]:
    """An instance create of `template_id` named `name` (None: a generated name); the
    stored name and `field_data`."""
    async with session_factory() as s:
        pid_box.set_result(await _backend_pid(s))
        device = await create_dynamic_instance_device(
            s,
            template_id,
            reservation_id or uuid.uuid4(),
            name=name,
            field_data=dict(RECIPE_FIELDS),
        )
        return device.name, dict(device.field_data)


async def _update(session_factory, template_id, pid_box: asyncio.Future, **changes):
    async with session_factory() as s:
        pid_box.set_result(await _backend_pid(s))
        return await update_template(s, template_id, TemplateUpdate(**changes))


async def _stored(session_factory, template_id) -> tuple[str, list]:
    async with session_factory() as s:
        row = (
            await s.execute(
                select(DeviceTemplate.name, DeviceTemplate.sections).where(
                    DeviceTemplate.id == template_id
                )
            )
        ).one()
        return row.name, row.sections


async def _instances(session_factory, template_id) -> list[dict]:
    async with session_factory() as s:
        rows = await s.execute(select(Device.field_data).where(Device.template_id == template_id))
        return [dict(field_data) for field_data in rows.scalars()]


async def test_an_open_instance_create_makes_the_update_wait_and_then_refuse_it(
    session_factory, lab, started, tag
):
    """The holder takes the device name; the create reads the template FOR SHARE and
    waits on its insert. The update then waits for the template row; when the holder
    rolls back, the create commits, and the update counts that instance and answers
    409, leaving the template as stored."""
    loop = asyncio.get_running_loop()
    name = f"pg-live-instance-{tag}"
    async with session_factory() as holder:
        holder.add(
            Device(
                name=name,
                template_id=lab["device"],
                topology_type=TopologyType.PHYSICAL,
                status=DeviceStatus.AVAILABLE,
                field_data={},
            )
        )
        await holder.flush()
        create_pid, update_pid = loop.create_future(), loop.create_future()
        create = asyncio.create_task(_create(session_factory, lab["dynamic"], name, create_pid))
        started.append(create)
        await _wait_until_blocked(session_factory, await create_pid)
        update = asyncio.create_task(
            _update(session_factory, lab["dynamic"], update_pid, sections=NEW_SECTIONS)
        )
        started.append(update)
        await _wait_until_blocked(session_factory, await update_pid)
        await holder.rollback()
    created, refused = await asyncio.gather(create, update, return_exceptions=True)
    assert created == (name, {**RECIPE_FIELDS, "pw": "old-default"})
    assert isinstance(refused, HTTPException), refused
    assert (refused.status_code, refused.detail) == (409, PASSWORD_FIELD_IN_USE_DETAIL)
    assert await _stored(session_factory, lab["dynamic"]) == (f"pg-live-dyn-{tag}", OLD_SECTIONS)


async def test_an_open_update_makes_the_instance_create_wait_and_store_the_new_fields(
    session_factory, lab, started, tag
):
    """The holder takes the template's new name; the update reads the template FOR
    UPDATE, finds no instance, and waits on its write of the name. The create then
    waits for the template row; when the holder rolls back, the update commits, and
    the create validates against the new sections: it stores `pin` with the new
    default, and no `pw`."""
    loop = asyncio.get_running_loop()
    new_name = f"pg-live-dyn-renamed-{tag}"
    async with session_factory() as holder:
        holder.add(DeviceTemplate(name=new_name, vendor="V", model="M", sections=[]))
        await holder.flush()
        update_pid, create_pid = loop.create_future(), loop.create_future()
        update = asyncio.create_task(
            _update(
                session_factory, lab["dynamic"], update_pid, name=new_name, sections=NEW_SECTIONS
            )
        )
        started.append(update)
        await _wait_until_blocked(session_factory, await update_pid)
        create = asyncio.create_task(
            _create(session_factory, lab["dynamic"], f"pg-live-instance-{tag}", create_pid)
        )
        started.append(create)
        await _wait_until_blocked(session_factory, await create_pid)
        await holder.rollback()
    updated, (_, stored) = await asyncio.gather(update, create)
    assert updated is not None
    assert await _stored(session_factory, lab["dynamic"]) == (new_name, NEW_STORED)
    assert stored == {**RECIPE_FIELDS, "pin": "new-default"}
    assert await _instances(session_factory, lab["dynamic"]) == [stored]


async def test_a_generated_name_retry_reads_the_template_again_after_its_rollback(
    session_factory, lab, started, tag
):
    """A create with a generated name whose first name is taken rolls that insert back,
    which lets go of the template row. The holder takes the first generated name and
    the create waits on its insert; an update waits for the template row. The holder
    commits the name, so the create's insert is refused and rolled back; the update
    then takes the row, finds no instance, and commits the new sections, and the
    create, reading the row FOR SHARE again before its next name, stores the new field
    set under the second name."""
    loop = asyncio.get_running_loop()
    reservation_id = uuid.uuid4()
    first = generated_device_name(f"pg-live-dyn-{tag}", reservation_id, 1)
    async with session_factory() as holder:
        holder.add(
            Device(
                name=first,
                template_id=lab["device"],
                topology_type=TopologyType.PHYSICAL,
                status=DeviceStatus.AVAILABLE,
                field_data={},
            )
        )
        await holder.flush()
        create_pid, update_pid = loop.create_future(), loop.create_future()
        create = asyncio.create_task(
            _create(session_factory, lab["dynamic"], None, create_pid, reservation_id)
        )
        started.append(create)
        await _wait_until_blocked(session_factory, await create_pid)
        update = asyncio.create_task(
            _update(session_factory, lab["dynamic"], update_pid, sections=NEW_SECTIONS)
        )
        started.append(update)
        await _wait_until_blocked(session_factory, await update_pid)
        await holder.commit()
    updated, created = await asyncio.gather(update, create)
    assert updated is not None
    assert await _stored(session_factory, lab["dynamic"]) == (f"pg-live-dyn-{tag}", NEW_STORED)
    assert created == (
        generated_device_name(f"pg-live-dyn-{tag}", reservation_id, 2),
        {**RECIPE_FIELDS, "pin": "new-default"},
    )


async def test_an_update_that_waited_judges_the_sections_stored_while_it_waited(
    session_factory, lab, started, tag
):
    """An instance exists. Update A adds a password field `pin` (it keeps `pw`, so it is
    allowed) and waits on its write of the name the holder takes. Update B, whose
    sections hold `pw` alone, reads the template (still without `pin`) and then waits
    for the row. When the holder rolls back, A commits; B, judging the row as it is
    now, drops `pin` and is refused with 409, so the template keeps A's sections."""
    loop = asyncio.get_running_loop()
    async with session_factory() as s:
        s.add(
            Device(
                name=f"pg-live-instance-{tag}",
                template_id=lab["dynamic"],
                topology_type=TopologyType.CLOUD,
                status=DeviceStatus.RESERVED,
                field_data={**RECIPE_FIELDS, "pw": "old-default"},
            )
        )
        await s.commit()
    with_pin = [
        {
            "name": "Access",
            "fields": [*OLD_SECTIONS[0]["fields"], _field("pin", default="new-default")],
        }
    ]
    new_name = f"pg-live-dyn-renamed-{tag}"
    async with session_factory() as holder:
        holder.add(DeviceTemplate(name=new_name, vendor="V", model="M", sections=[]))
        await holder.flush()
        a_pid, b_pid = loop.create_future(), loop.create_future()
        a = asyncio.create_task(
            _update(session_factory, lab["dynamic"], a_pid, name=new_name, sections=with_pin)
        )
        started.append(a)
        await _wait_until_blocked(session_factory, await a_pid)
        b = asyncio.create_task(
            _update(session_factory, lab["dynamic"], b_pid, sections=OLD_SECTIONS)
        )
        started.append(b)
        await _wait_until_blocked(session_factory, await b_pid)
        await holder.rollback()
    updated, refused = await asyncio.gather(a, b, return_exceptions=True)
    assert updated is not None and not isinstance(updated, BaseException), updated
    assert isinstance(refused, HTTPException), refused
    assert (refused.status_code, refused.detail) == (409, PASSWORD_FIELD_IN_USE_DETAIL)
    expected = [section.model_dump() for section in TemplateUpdate(sections=with_pin).sections]
    assert await _stored(session_factory, lab["dynamic"]) == (new_name, expected)


# ---- a driver or hypervisor change and an instance create (INV-TPL-33) ----


async def _seed_recipe_rows(s, tag: str) -> dict[str, list[uuid.UUID]]:
    """Two Hypervisor-type drivers and two hypervisors named with `tag`."""
    drivers = [
        DriverPackage(
            name=f"pg-live-drv-{n}-{tag}",
            connection_type="Hypervisor",
            filename="driver.zip",
            storage_key=f"pg-live/{tag}/{n}",
            size_bytes=4,
            sha256="0" * 64,
            uploaded_by="pg-live",
        )
        for n in (1, 2)
    ]
    hypervisors = [
        Hypervisor(
            name=f"pg-live-hv-{n}-{tag}",
            endpoint="https://hv.example:8006",
            hypervisor_type="proxmox",
            secret_id=uuid.uuid4(),
        )
        for n in (1, 2)
    ]
    s.add_all([*drivers, *hypervisors])
    await s.flush()
    return {"drivers": [d.id for d in drivers], "hypervisors": [h.id for h in hypervisors]}


async def _delete_recipe_rows(session_factory, name_part: str) -> None:
    async with session_factory() as s:
        await s.execute(delete(DriverPackage).where(DriverPackage.name.contains(name_part)))
        await s.execute(delete(Hypervisor).where(Hypervisor.name.contains(name_part)))
        await s.commit()


@pytest.fixture
async def recipe_rows(session_factory, tag):
    """This test's drivers and hypervisors, and a foreign dynamic template on a foreign
    driver and hypervisor with an instance device. Set up before `lab`, so `lab`
    snapshots the foreign rows and deletes this test's templates and devices before
    these rows are deleted."""
    foreign_tag = uuid.uuid4().hex[:10]
    async with session_factory() as s:
        own = await _seed_recipe_rows(s, tag)
        foreign = await _seed_recipe_rows(s, foreign_tag)
        template = DeviceTemplate(
            name=f"pg-live-recipe-foreign-{foreign_tag}",
            vendor="V",
            model="M",
            template_type="dynamic",
            driver_id=foreign["drivers"][0],
            hypervisor_id=foreign["hypervisors"][0],
            sections=OLD_SECTIONS,
        )
        s.add(template)
        await s.flush()
        s.add(
            Device(
                name=f"pg-live-recipe-foreign-instance-{foreign_tag}",
                template_id=template.id,
                topology_type=TopologyType.CLOUD,
                status=DeviceStatus.RESERVED,
                field_data={"pw": "foreign-secret", "mgmt": "10.9.9.8"},
            )
        )
        await s.commit()
    try:
        yield own
    finally:
        try:
            await _delete_named(session_factory, foreign_tag)
        finally:
            await _delete_recipe_rows(session_factory, foreign_tag)
            await _delete_recipe_rows(session_factory, tag)


@pytest.fixture
async def recipe_template(session_factory, recipe_rows, lab, tag) -> dict:
    """A dynamic template on this test's first driver and first hypervisor, with no
    instance; its id, and the second driver's and hypervisor's ids."""
    async with session_factory() as s:
        template = DeviceTemplate(
            name=f"pg-live-recipe-{tag}",
            vendor="V",
            model="M",
            template_type="dynamic",
            driver_id=recipe_rows["drivers"][0],
            hypervisor_id=recipe_rows["hypervisors"][0],
            sections=OLD_SECTIONS,
        )
        s.add(template)
        await s.commit()
    return {
        "id": template.id,
        "driver_id": (recipe_rows["drivers"][0], recipe_rows["drivers"][1]),
        "hypervisor_id": (recipe_rows["hypervisors"][0], recipe_rows["hypervisors"][1]),
    }


RECIPE_FIELDS_CHANGED = {
    "driver_id": DRIVER_IN_USE_DETAIL,
    "hypervisor_id": HYPERVISOR_IN_USE_DETAIL,
}


async def _recipe(session_factory, template_id) -> tuple[str, uuid.UUID, uuid.UUID]:
    async with session_factory() as s:
        row = (
            await s.execute(
                select(
                    DeviceTemplate.name, DeviceTemplate.driver_id, DeviceTemplate.hypervisor_id
                ).where(DeviceTemplate.id == template_id)
            )
        ).one()
        return row.name, row.driver_id, row.hypervisor_id


@pytest.mark.parametrize("field", list(RECIPE_FIELDS_CHANGED))
async def test_an_open_instance_create_makes_a_recipe_change_wait_and_then_refuse_it(
    session_factory, recipe_template, started, tag, field
):
    """The holder takes the device name; the create reads the template FOR SHARE and
    waits on its insert. The change, which names no sections, waits for the template
    row; when the holder rolls back, the create commits, and the change counts that
    instance and answers 409 with its field's text, the template keeping its name,
    driver, and hypervisor."""
    loop = asyncio.get_running_loop()
    template_id = recipe_template["id"]
    before = await _recipe(session_factory, template_id)
    name = f"pg-live-recipe-instance-{tag}"
    async with session_factory() as holder:
        holder.add(
            Device(
                name=name,
                template_id=template_id,
                topology_type=TopologyType.CLOUD,
                status=DeviceStatus.RESERVED,
                field_data={},
            )
        )
        await holder.flush()
        create_pid, update_pid = loop.create_future(), loop.create_future()
        create = asyncio.create_task(_create(session_factory, template_id, name, create_pid))
        started.append(create)
        await _wait_until_blocked(session_factory, await create_pid)
        change = {"name": f"pg-live-recipe-renamed-{tag}", field: recipe_template[field][1]}
        update = asyncio.create_task(_update(session_factory, template_id, update_pid, **change))
        started.append(update)
        await _wait_until_blocked(session_factory, await update_pid)
        await holder.rollback()
    created, refused = await asyncio.gather(create, update, return_exceptions=True)
    assert created == (name, {**RECIPE_FIELDS, "pw": "old-default"})
    assert isinstance(refused, HTTPException), refused
    assert (refused.status_code, refused.detail) == (409, RECIPE_FIELDS_CHANGED[field])
    assert await _recipe(session_factory, template_id) == before


@pytest.mark.parametrize("field", list(RECIPE_FIELDS_CHANGED))
async def test_an_open_recipe_change_makes_the_instance_create_wait_and_commits_first(
    session_factory, recipe_template, started, tag, field
):
    """The holder takes the template's new name; the change reads the template FOR
    UPDATE, finds no instance, and waits on its write of the name. The create then
    waits for the template row; when the holder rolls back, the change commits with no
    instance beside it, and the create follows, against the changed template."""
    loop = asyncio.get_running_loop()
    template_id = recipe_template["id"]
    new_name = f"pg-live-recipe-renamed-{tag}"
    async with session_factory() as holder:
        holder.add(DeviceTemplate(name=new_name, vendor="V", model="M", sections=[]))
        await holder.flush()
        update_pid, create_pid = loop.create_future(), loop.create_future()
        change = {"name": new_name, field: recipe_template[field][1]}
        update = asyncio.create_task(_update(session_factory, template_id, update_pid, **change))
        started.append(update)
        await _wait_until_blocked(session_factory, await update_pid)
        create = asyncio.create_task(
            _create(session_factory, template_id, f"pg-live-recipe-instance-{tag}", create_pid)
        )
        started.append(create)
        await _wait_until_blocked(session_factory, await create_pid)
        await holder.rollback()
    updated, (_, stored) = await asyncio.gather(update, create)
    assert updated is not None
    _, driver_id, hypervisor_id = await _recipe(session_factory, template_id)
    expected = {
        "driver_id": recipe_template["driver_id"][0],
        "hypervisor_id": recipe_template["hypervisor_id"][0],
        field: recipe_template[field][1],
    }
    assert {"driver_id": driver_id, "hypervisor_id": hypervisor_id} == expected
    assert stored == {**RECIPE_FIELDS, "pw": "old-default"}
    assert await _instances(session_factory, template_id) == [stored]


@pytest.mark.parametrize("field", list(RECIPE_FIELDS_CHANGED))
async def test_a_recipe_change_that_waited_judges_the_value_stored_while_it_waited(
    session_factory, recipe_template, started, tag, field
):
    """No instance yet. Update A changes the field from its first value to its second
    (allowed) and waits on its write of the name the holder takes. An instance create
    then waits for the row, and after it update B, whose body names the FIRST value,
    which is the value B read before it waited. When the holder rolls back, A commits,
    the create commits an instance, and B, judging the row as it is now, is a change
    back to the first value beside an instance: refused with 409, so the template
    keeps A's value."""
    loop = asyncio.get_running_loop()
    template_id = recipe_template["id"]
    first, second = recipe_template[field]
    new_name = f"pg-live-recipe-renamed-{tag}"
    instance = f"pg-live-recipe-instance-{tag}"
    async with session_factory() as holder:
        holder.add(DeviceTemplate(name=new_name, vendor="V", model="M", sections=[]))
        await holder.flush()
        a_pid, create_pid, b_pid = (loop.create_future() for _ in range(3))
        a = asyncio.create_task(
            _update(session_factory, template_id, a_pid, name=new_name, **{field: second})
        )
        started.append(a)
        await _wait_until_blocked(session_factory, await a_pid)
        create = asyncio.create_task(_create(session_factory, template_id, instance, create_pid))
        started.append(create)
        await _wait_until_blocked(session_factory, await create_pid)
        b = asyncio.create_task(_update(session_factory, template_id, b_pid, **{field: first}))
        started.append(b)
        await _wait_until_blocked(session_factory, await b_pid)
        await holder.rollback()
    updated, created, refused = await asyncio.gather(a, create, b, return_exceptions=True)
    assert updated is not None and not isinstance(updated, BaseException), updated
    assert created == (instance, {**RECIPE_FIELDS, "pw": "old-default"})
    assert isinstance(refused, HTTPException), refused
    assert (refused.status_code, refused.detail) == (409, RECIPE_FIELDS_CHANGED[field])
    name, driver_id, hypervisor_id = await _recipe(session_factory, template_id)
    assert name == new_name
    assert {"driver_id": driver_id, "hypervisor_id": hypervisor_id}[field] == second
