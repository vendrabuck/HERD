import logging
import uuid

from fastapi import HTTPException
from sqlalchemy import Uuid, delete, exists, insert, literal, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.exc import StaleDataError

from app.models.device import Device
from app.models.device_group import DeviceGroup, DeviceGroupDevice, DeviceGroupPermission
from app.schemas.device_group import DeviceGroupUpdate
from app.services.db_refusal import (
    FOREIGN_KEY_VIOLATION,
    UNIQUE_VIOLATION,
    read_committed,
    sqlstate_of,
)

logger = logging.getLogger(__name__)

# The default group every new device joins, found by this name (INV-DEV-4, INV-GRP-16).
NO_POOL_GROUP_NAME = "No Pool"


async def create_device_group(
    db: AsyncSession, name: str, description: str | None, created_by: uuid.UUID | None = None
) -> DeviceGroup:
    group = DeviceGroup(name=name, description=description, created_by=created_by)
    db.add(group)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        # Only a unique violation (SQLSTATE 23505) is a taken name; any other refusal
        # propagates (issue #1829).
        if sqlstate_of(exc) != UNIQUE_VIOLATION:
            raise
        raise HTTPException(
            status_code=409, detail=f"Device group '{name}' already exists"
        ) from exc
    # Read back: another request may have deleted the group since the commit (issue
    # #1829); the answer is then the unknown group's.
    stored = await read_committed(db, DeviceGroup, group.id)
    if stored is None:
        raise HTTPException(status_code=404, detail="Device group not found")
    return stored


async def list_device_groups(
    db: AsyncSession, skip: int = 0, limit: int = 50
) -> tuple[list[DeviceGroup], int]:
    base_query = select(DeviceGroup)

    from sqlalchemy import func

    count_query = select(func.count()).select_from(base_query.subquery())
    total = (await db.execute(count_query)).scalar() or 0

    result = await db.execute(
        base_query.options(selectinload(DeviceGroup.devices), selectinload(DeviceGroup.permissions))
        .order_by(DeviceGroup.name)
        .offset(skip)
        .limit(limit)
    )
    return list(result.unique().scalars().all()), total


async def get_device_group(db: AsyncSession, group_id: uuid.UUID) -> DeviceGroup | None:
    result = await db.execute(
        select(DeviceGroup)
        .where(DeviceGroup.id == group_id)
        .options(selectinload(DeviceGroup.devices), selectinload(DeviceGroup.permissions))
    )
    return result.unique().scalar_one_or_none()


async def update_device_group(
    db: AsyncSession,
    group: DeviceGroup,
    data: DeviceGroupUpdate,
    modified_by: uuid.UUID | None = None,
) -> DeviceGroup:
    # Only the fields the body names change: an omitted field is kept, and an
    # explicit null description clears it (issue #1654; the edit form sends
    # null for a blank description). A null name is refused by the schema.
    # The name for a 409 is read before the commit: a rollback expires the row,
    # and a body that does not name the group would otherwise say 'None'.
    conflict_name = data.name or group.name
    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(group, field, value)
    if modified_by is not None:
        group.modified_by = modified_by
    # The group can be deleted by another request after the route read it: the
    # UPDATE then changes no row, or the read-back finds none, and the answer is the
    # unknown group's (issue #1829).
    group_id = group.id
    try:
        await db.commit()
    except StaleDataError:
        await db.rollback()
        raise HTTPException(status_code=404, detail="Device group not found")
    except IntegrityError as exc:
        await db.rollback()
        # Only a unique violation (SQLSTATE 23505) is a taken name; any other refusal
        # propagates (issue #1829).
        if sqlstate_of(exc) != UNIQUE_VIOLATION:
            raise
        raise HTTPException(
            status_code=409, detail=f"Device group '{conflict_name}' already exists"
        ) from exc
    stored = await read_committed(db, DeviceGroup, group_id)
    if stored is None:
        raise HTTPException(status_code=404, detail="Device group not found")
    return stored


async def delete_device_group(db: AsyncSession, group: DeviceGroup) -> None:
    await db.delete(group)
    await db.commit()


async def _remove_from_no_pool(db: AsyncSession, device_ids: list[uuid.UUID]) -> None:
    """Remove devices from the 'No Pool' default group if they are in it."""
    no_pool = await get_no_pool_group(db)
    if not no_pool:
        return
    await db.execute(
        delete(DeviceGroupDevice).where(
            DeviceGroupDevice.device_group_id == no_pool.id,
            DeviceGroupDevice.device_id.in_(device_ids),
        )
    )


async def bulk_add_devices(
    db: AsyncSession, group_id: uuid.UUID, device_ids: list[uuid.UUID]
) -> tuple[int, int]:
    """Add devices to a group; return (added, skipped as already members).

    Every requested id is resolved against `devices` BEFORE anything is
    inserted (issue #1019). An unknown id used to fail the foreign key at an
    autoflush outside any error handling, a 500 that also discarded the valid
    rows. The response shape is counts only, with no per-row slot to report a
    missing device in, so the request is all or nothing: any unknown id is a
    422 naming every unknown id, and nothing is added.
    """
    requested = set(device_ids)
    await _refuse_unknown_devices(db, requested)
    added = 0
    skipped = 0
    added_ids: list[uuid.UUID] = []
    # The existence checks below flush the rows added before them, so a refusal can
    # come at any of them as well as at the commit: one handler covers both.
    try:
        for device_id in device_ids:
            existing = await db.execute(
                select(DeviceGroupDevice).where(
                    DeviceGroupDevice.device_group_id == group_id,
                    DeviceGroupDevice.device_id == device_id,
                )
            )
            if existing.scalar_one_or_none():
                skipped += 1
                continue
            entry = DeviceGroupDevice(device_group_id=group_id, device_id=device_id)
            db.add(entry)
            added_ids.append(device_id)
            added += 1
        # Auto-remove from "No Pool" when added to any other group
        if added_ids:
            no_pool = await get_no_pool_group(db)
            if not no_pool or group_id != no_pool.id:
                await _remove_from_no_pool(db, added_ids)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        sqlstate = sqlstate_of(exc)
        if sqlstate == FOREIGN_KEY_VIOLATION:
            # A device, or the group, was deleted by another request after the
            # checks above (issue #1829): the answer is the refusal for whichever
            # is gone now, and nothing is added.
            await _refuse_unknown_devices(db, requested)
            raise HTTPException(status_code=404, detail="Device group not found") from exc
        if sqlstate != UNIQUE_VIOLATION:
            raise
        # A concurrent request added one or more of the same (group, device)
        # rows between our existence check and this commit, tripping the unique
        # constraint. Roll back and recount what is actually present so the
        # returned (added, skipped) reflects reality instead of raising a 500.
        present = await db.execute(
            select(DeviceGroupDevice.device_id).where(
                DeviceGroupDevice.device_group_id == group_id,
                DeviceGroupDevice.device_id.in_(device_ids),
            )
        )
        present_ids = {row[0] for row in present.all()}
        added = len(present_ids)
        skipped = len(set(device_ids)) - added
    return added, skipped


async def _refuse_unknown_devices(db: AsyncSession, requested: set[uuid.UUID]) -> None:
    """422 naming every requested device id that is not in `devices` (issue #1019)."""
    if not requested:
        return
    found = set(
        (await db.execute(select(Device.id).where(Device.id.in_(requested)))).scalars().all()
    )
    missing = requested - found
    if missing:
        raise HTTPException(
            status_code=422,
            detail="Devices not found: " + ", ".join(sorted(str(m) for m in missing)),
        )


async def bulk_remove_devices(
    db: AsyncSession, group_id: uuid.UUID, device_ids: list[uuid.UUID]
) -> tuple[int, int]:
    removed = 0
    not_found = 0
    for device_id in device_ids:
        result = await db.execute(
            select(DeviceGroupDevice).where(
                DeviceGroupDevice.device_group_id == group_id,
                DeviceGroupDevice.device_id == device_id,
            )
        )
        entry = result.scalar_one_or_none()
        if entry:
            await db.delete(entry)
            removed += 1
        else:
            not_found += 1
    await db.commit()
    return removed, not_found


async def bulk_add_user_groups(
    db: AsyncSession,
    group_id: uuid.UUID,
    user_group_ids: list[uuid.UUID],
    assigned_by: uuid.UUID | None = None,
) -> tuple[int, int]:
    added = 0
    skipped = 0
    # The existence checks below flush the rows added before them, so a refusal can
    # come at any of them as well as at the commit: one handler covers both.
    try:
        for ug_id in user_group_ids:
            existing = await db.execute(
                select(DeviceGroupPermission).where(
                    DeviceGroupPermission.device_group_id == group_id,
                    DeviceGroupPermission.user_group_id == ug_id,
                )
            )
            if existing.scalar_one_or_none():
                skipped += 1
                continue
            entry = DeviceGroupPermission(
                device_group_id=group_id, user_group_id=ug_id, assigned_by=assigned_by
            )
            db.add(entry)
            added += 1
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        sqlstate = sqlstate_of(exc)
        if sqlstate == FOREIGN_KEY_VIOLATION:
            # A grant references only its group (a user group id is not checked,
            # INV-GRP-9): the group was deleted by another request after the route
            # read it (issue #1829), and nothing is added.
            raise HTTPException(status_code=404, detail="Device group not found") from exc
        if sqlstate != UNIQUE_VIOLATION:
            raise
        # Concurrent duplicate insert tripped the unique constraint between our
        # existence check and this commit. Roll back and recount the actually-
        # present rows so (added, skipped) stays correct instead of raising 500.
        present = await db.execute(
            select(DeviceGroupPermission.user_group_id).where(
                DeviceGroupPermission.device_group_id == group_id,
                DeviceGroupPermission.user_group_id.in_(user_group_ids),
            )
        )
        present_ids = {row[0] for row in present.all()}
        added = len(present_ids)
        skipped = len(set(user_group_ids)) - added
    return added, skipped


async def bulk_remove_user_groups(
    db: AsyncSession, group_id: uuid.UUID, user_group_ids: list[uuid.UUID]
) -> tuple[int, int]:
    removed = 0
    not_found = 0
    for ug_id in user_group_ids:
        result = await db.execute(
            select(DeviceGroupPermission).where(
                DeviceGroupPermission.device_group_id == group_id,
                DeviceGroupPermission.user_group_id == ug_id,
            )
        )
        entry = result.scalar_one_or_none()
        if entry:
            await db.delete(entry)
            removed += 1
        else:
            not_found += 1
    await db.commit()
    return removed, not_found


async def get_visible_device_ids(
    db: AsyncSession, user_group_ids: list[uuid.UUID]
) -> set[uuid.UUID]:
    """Return the set of device IDs accessible to the given user groups."""
    if not user_group_ids:
        return set()
    result = await db.execute(
        select(DeviceGroupDevice.device_id)
        .join(
            DeviceGroupPermission,
            DeviceGroupPermission.device_group_id == DeviceGroupDevice.device_group_id,
        )
        .where(DeviceGroupPermission.user_group_id.in_(user_group_ids))
    )
    return {row[0] for row in result.all()}


async def get_permitted_device_group_ids(
    db: AsyncSession, user_group_ids: list[uuid.UUID]
) -> set[uuid.UUID]:
    """Return the device groups the given user groups hold a permission on.

    The same DeviceGroupPermission rows `get_visible_device_ids` joins through;
    used for the dynamic-template gate (issue #1053), where a template is
    visible through its hypervisor's device group rather than through device
    membership.
    """
    if not user_group_ids:
        return set()
    result = await db.execute(
        select(DeviceGroupPermission.device_group_id).where(
            DeviceGroupPermission.user_group_id.in_(user_group_ids)
        )
    )
    return {row[0] for row in result.all()}


async def get_device_groups_for_device(db: AsyncSession, device_id: uuid.UUID) -> list[DeviceGroup]:
    """Return all device groups that contain the given device, with permissions loaded."""
    result = await db.execute(
        select(DeviceGroup)
        .join(DeviceGroupDevice, DeviceGroupDevice.device_group_id == DeviceGroup.id)
        .where(DeviceGroupDevice.device_id == device_id)
        .options(selectinload(DeviceGroup.permissions))
        .order_by(DeviceGroup.name)
    )
    return list(result.unique().scalars().all())


async def get_no_pool_group(db: AsyncSession) -> DeviceGroup | None:
    result = await db.execute(select(DeviceGroup).where(DeviceGroup.name == NO_POOL_GROUP_NAME))
    return result.scalar_one_or_none()


async def add_device_to_no_pool(db: AsyncSession, device_id: uuid.UUID) -> None:
    """Write a new device's membership of the 'No Pool' default group in the caller's
    transaction, which holds the device's own insert: this function neither commits nor
    rolls back, so the two are stored together or not at all (INV-DEV-4).

    One statement finds the group, holds its row `FOR KEY SHARE`, and inserts the
    membership. A group that is missing, or that another request deletes or renames
    first (the statement waits for one in progress), gives no row to insert, and neither
    does a membership that is already there: no refusal has to be told apart, and any
    error of the statement is the caller's failure. A delete or a rename that comes
    after the statement waits for the caller's commit. SQLite has no row locks and
    ignores the clause; it has one writer at a time."""
    already_in = exists().where(
        DeviceGroupDevice.device_group_id == DeviceGroup.id,
        DeviceGroupDevice.device_id == device_id,
    )
    group = (
        select(DeviceGroup.id, literal(device_id, Uuid(as_uuid=True)))
        .where(DeviceGroup.name == NO_POOL_GROUP_NAME, ~already_in)
        .with_for_update(read=True, key_share=True)
    )
    columns = [DeviceGroupDevice.device_group_id, DeviceGroupDevice.device_id]
    await db.execute(insert(DeviceGroupDevice).from_select(columns, group))
