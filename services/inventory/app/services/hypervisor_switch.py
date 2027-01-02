"""The device that stands for a hypervisor in the wiring: its switch device (ADR 0021,
issue #2653, INV-HYP-18 to INV-HYP-20).

A hypervisor may name one device, its virtual bridge seen as a Layer 2 switch, by which a
dynamic instance's network cards are reached. This module holds what makes a device one:

- it is a device whose driver is a `Layer 2 Switch` package, and no other hypervisor names
  it (`validate_switch_device`). A dynamic instance can be none, since its template's
  driver is a `Hypervisor` package (INV-TPL-13);
- while it is named it stays one: the driver of its template, and the type of that driver,
  are not changed to another type (`refuse_ending_a_switch`), and the device is not deleted
  (`refuse_delete_of_a_switch`; the foreign key refuses what comes between).

The naming holds the device's row, its template's, and its driver's until it commits, and
a change of either of the last two holds that row before it looks for a hypervisor. So of
a naming and such a change one waits for the other and then sees what it stored. SQLite
has no row locks and ignores the clauses.
"""

import uuid

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.device import Device
from app.models.driver_package import ConnectionType, DriverPackage
from app.models.hypervisor import Hypervisor
from app.models.template import DeviceTemplate

SWITCH_CONNECTION_TYPE = ConnectionType.L2_SWITCH.value

SWITCH_DEVICE_UNKNOWN_DETAIL = "Switch device does not exist"
SWITCH_DEVICE_TYPE_DETAIL = (
    f"The switch device of a hypervisor must use a driver of type '{SWITCH_CONNECTION_TYPE}'"
)
TEMPLATE_GIVES_A_SWITCH_DETAIL = (
    "Cannot change the driver: a hypervisor names a device of this template as its switch, "
    f"and that takes a driver of type '{SWITCH_CONNECTION_TYPE}'"
)
DRIVER_GIVES_A_SWITCH_DETAIL = (
    "Cannot change connection_type: a hypervisor names a device with this driver as its "
    f"switch, and that takes a driver of type '{SWITCH_CONNECTION_TYPE}'"
)


async def _name_of_hypervisor_naming(db: AsyncSession, device_id: uuid.UUID) -> str | None:
    found = await db.execute(
        select(Hypervisor.name).where(Hypervisor.switch_device_id == device_id)
    )
    return found.scalar_one_or_none()


async def validate_switch_device(db: AsyncSession, device_id: uuid.UUID) -> None:
    """422 unless `device_id` names a device whose driver is a `Layer 2 Switch` package, 409
    when another hypervisor names it already. The caller writes the naming in the same
    transaction; of two hypervisors naming one device at once the second waits for the
    device's row and then finds the first."""
    template_id = (
        await db.execute(
            select(Device.template_id)
            .where(Device.id == device_id)
            .with_for_update(key_share=True, of=Device)
        )
    ).scalar_one_or_none()
    if template_id is None:
        raise HTTPException(status_code=422, detail=SWITCH_DEVICE_UNKNOWN_DETAIL)
    driver_id = (
        await db.execute(
            select(DeviceTemplate.driver_id)
            .where(DeviceTemplate.id == template_id)
            .with_for_update(read=True)
        )
    ).scalar_one_or_none()
    connection_type = (
        await db.execute(
            select(DriverPackage.connection_type)
            .where(DriverPackage.id == driver_id)
            .with_for_update(read=True)
        )
    ).scalar_one_or_none()
    if connection_type != SWITCH_CONNECTION_TYPE:
        raise HTTPException(status_code=422, detail=SWITCH_DEVICE_TYPE_DETAIL)
    holder = await _name_of_hypervisor_naming(db, device_id)
    if holder is not None:
        raise HTTPException(
            status_code=409, detail=f"Hypervisor '{holder}' already names this device as its switch"
        )


async def refuse_delete_of_a_switch(db: AsyncSession, device_id: uuid.UUID) -> None:
    """409 when a hypervisor names the device; the admin takes it off the hypervisor first."""
    holder = await _name_of_hypervisor_naming(db, device_id)
    if holder is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot delete device: hypervisor '{holder}' names it as its switch",
        )


async def refuse_ending_a_switch(
    db: AsyncSession,
    connection_type: str | None,
    detail: str,
    *,
    template_id: uuid.UUID | None = None,
    driver_id: uuid.UUID | None = None,
) -> None:
    """409 `detail` when a template (its driver) or a driver (its type) would become one of
    `connection_type`, which is no switch, while a hypervisor names a device of it. Exactly
    one id is given, the row about to change; it is held until the caller commits."""
    if connection_type == SWITCH_CONNECTION_TYPE:
        return
    if template_id is not None:
        changed, of_the_row = DeviceTemplate, DeviceTemplate.id == template_id
    else:
        changed, of_the_row = DriverPackage, DeviceTemplate.driver_id == driver_id
    await db.execute(
        select(changed.id)
        .where(changed.id == (template_id or driver_id))
        .with_for_update(key_share=True)
    )
    named = await db.execute(
        select(Hypervisor.id)
        .join(Device, Device.id == Hypervisor.switch_device_id)
        .join(DeviceTemplate, DeviceTemplate.id == Device.template_id)
        .where(of_the_row)
        .limit(1)
    )
    if named.first() is not None:
        raise HTTPException(status_code=409, detail=detail)
