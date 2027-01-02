import logging
import uuid

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from app.models.device import Device
from app.models.port import Port
from app.models.template import DeviceTemplate
from app.schemas.port import BulkPortCreate, PortCreate, PortUpdate
from app.services.db_refusal import FOREIGN_KEY_VIOLATION, read_committed, sqlstate_of
from app.services.inventory_service import validate_field_data
from app.services.port_cabling_guard import assert_port_uncabled

logger = logging.getLogger(__name__)

# A port create or update the database refused (issue #1829): for example the port's
# template deleted by another request after this one read it.
PORT_CONSTRAINT_DETAIL = "Port violates a database constraint"
# The create routes' unknown-device refusal (INV-PORT-3).
DEVICE_NOT_FOUND_DETAIL = "Device not found"
# A dynamic instance stored with the ports its recipe reported keeps exactly those (INV-DYN-14).
REPORTED_PORTS_DETAIL = (
    "The ports of this device are the network cards its recipe reported; they cannot be "
    "added, renamed, or deleted"
)


def _refuse_change_of_reported_ports(device: Device) -> None:
    if device.ports_reported:
        raise HTTPException(status_code=409, detail=REPORTED_PORTS_DETAIL)


async def _commit_port_write(db: AsyncSession, device_id: uuid.UUID | None = None) -> None:
    """Commit a port create or update; a refusal at commit answers 409
    `PORT_CONSTRAINT_DETAIL`, as INV-DEV-11 answers for a device write, naming no
    constraint and no statement. The refusal is classified by its SQLSTATE alone
    (``db_refusal.sqlstate_of``), which only the log line names: ports carry no
    unique constraint (INV-PORT-9). A create passes its `device_id`: a foreign-key
    refusal whose device is gone now (another request deleted it after this one read
    it) answers the create's own unknown-device 404 instead (issue #1829)."""
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        sqlstate = sqlstate_of(exc)
        logger.warning("port write refused by the database: sqlstate=%s", sqlstate or "none")
        if device_id is not None and sqlstate == FOREIGN_KEY_VIOLATION:
            still_there = await db.execute(select(Device.id).where(Device.id == device_id))
            if still_there.scalar_one_or_none() is None:
                raise HTTPException(status_code=404, detail=DEVICE_NOT_FOUND_DETAIL) from exc
        raise HTTPException(status_code=409, detail=PORT_CONSTRAINT_DETAIL) from exc


async def list_ports(db: AsyncSession, device_id: uuid.UUID) -> list[Port]:
    result = await db.execute(
        select(Port).where(Port.device_id == device_id).order_by(Port.created_at)
    )
    return list(result.unique().scalars().all())


async def get_port(db: AsyncSession, port_id: uuid.UUID) -> Port | None:
    result = await db.execute(select(Port).where(Port.id == port_id))
    return result.unique().scalar_one_or_none()


async def _validate_new_port(
    db: AsyncSession, device_id: uuid.UUID, data: PortCreate | BulkPortCreate
) -> None:
    """The checks a port create makes before it writes, one port or many: the device
    exists (404) and its ports are not the ones a recipe reported (409), the template
    exists and is a port template (422), and `field_data` fits the template."""
    device_result = await db.execute(select(Device).where(Device.id == device_id))
    device = device_result.unique().scalar_one_or_none()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    _refuse_change_of_reported_ports(device)

    template_result = await db.execute(
        select(DeviceTemplate).where(DeviceTemplate.id == data.template_id)
    )
    template = template_result.scalar_one_or_none()
    if not template:
        raise HTTPException(status_code=422, detail="Template not found")
    if template.template_type != "port":
        raise HTTPException(status_code=422, detail="Template is not a port template")

    validate_field_data(template, data.field_data)


async def create_port(db: AsyncSession, device_id: uuid.UUID, data: PortCreate) -> Port:
    await _validate_new_port(db, device_id, data)

    port = Port(
        name=data.name,
        device_id=device_id,
        template_id=data.template_id,
        field_data=data.field_data,
    )
    db.add(port)
    await _commit_port_write(db, device_id)
    # Read back: the device's delete may have removed the port (ON DELETE CASCADE)
    # since the commit (issue #1829).
    stored = await read_committed(db, Port, port.id)
    if stored is None:
        raise HTTPException(status_code=404, detail=DEVICE_NOT_FOUND_DETAIL)
    return stored


async def _refuse_change_of_ports_of(db: AsyncSession, port: Port) -> None:
    device = await db.get(Device, port.device_id)
    if device is not None:
        _refuse_change_of_reported_ports(device)


async def update_port(db: AsyncSession, port_id: uuid.UUID, data: PortUpdate) -> Port | None:
    port = await get_port(db, port_id)
    if not port:
        return None

    update_data = data.model_dump(exclude_unset=True)

    if "field_data" in update_data and update_data["field_data"] is not None:
        template_result = await db.execute(
            select(DeviceTemplate).where(DeviceTemplate.id == port.template_id)
        )
        template = template_result.scalar_one_or_none()
        if template:
            validate_field_data(template, update_data["field_data"], stored=port.field_data)

    # issue #1023: cabling names a port by its name, so a rename is refused
    # while any connection names the old one (409 port_cabled, 503 when
    # cabling cannot answer). A PUT that repeats the current name is no rename.
    new_name = update_data.get("name")
    if new_name is not None and new_name != port.name:
        await _refuse_change_of_ports_of(db, port)
        await assert_port_uncabled(port.device_id, port.name)

    for field, value in update_data.items():
        setattr(port, field, value)
    # The port can be deleted after the read above (its device's delete cascades to
    # it): the UPDATE then changes no row, or, when nothing changed or the delete came
    # after the commit, the read-back finds no row, and either way the answer is an
    # unknown port's (issue #1829).
    try:
        await _commit_port_write(db)
    except StaleDataError:
        await db.rollback()
        return None
    return await read_committed(db, Port, port_id)


async def create_ports_bulk(
    db: AsyncSession, device_id: uuid.UUID, data: BulkPortCreate
) -> list[Port]:
    await _validate_new_port(db, device_id, data)

    ports = [
        Port(
            name=f"{data.name_prefix}{data.starting_index + i}",
            device_id=device_id,
            template_id=data.template_id,
            field_data=data.field_data,
        )
        for i in range(data.instances)
    ]
    db.add_all(ports)
    await _commit_port_write(db, device_id)
    # Read back: the device's delete may have removed the ports (ON DELETE CASCADE)
    # since the commit (issue #1829).
    stored = [await read_committed(db, Port, port.id) for port in ports]
    if any(port is None for port in stored):
        raise HTTPException(status_code=404, detail=DEVICE_NOT_FOUND_DETAIL)
    return stored


async def delete_port(db: AsyncSession, port_id: uuid.UUID) -> bool:
    port = await get_port(db, port_id)
    if not port:
        return False
    await _refuse_change_of_ports_of(db, port)
    # issue #1023: refused while any cabling connection names the port.
    await assert_port_uncabled(port.device_id, port.name)
    await db.delete(port)
    await db.commit()
    return True
