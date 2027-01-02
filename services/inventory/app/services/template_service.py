import logging
import uuid
from collections.abc import Collection

from fastapi import HTTPException
from herd_common.driver_context import (
    case_colliding_field_keys,
    case_colliding_field_keys_detail,
    reserved_field_keys,
    reserved_field_keys_detail,
)
from herd_common.field_masking import (
    DYNAMIC_TEMPLATE_TYPE,
    any_case_match,
    defined_field_types,
    password_keys_not_kept,
    sections_name_their_fields,
)
from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from app.models.device import Device
from app.models.driver_package import ConnectionType, DriverPackage
from app.models.port import Port
from app.models.template import DeviceTemplate
from app.schemas.template import (
    PORT_TEMPLATE_ON_DYNAMIC_ONLY_MESSAGE,
    TemplateCreate,
    TemplateUpdate,
    field_key_characters_detail,
    field_key_is_valid,
    section_field_keys,
)
from app.services.db_refusal import (
    FOREIGN_KEY_VIOLATION,
    UNIQUE_VIOLATION,
    read_committed,
    sqlstate_of,
)
from app.services.hypervisor_switch import (
    TEMPLATE_GIVES_A_SWITCH_DETAIL,
    refuse_ending_a_switch,
)
from app.services.live_ledger import (
    ADMIN_LOCK_TIMEOUT_MS,
    DRIVER_LIVE_ROWS_DETAIL,
    HYPERVISOR_LIVE_ROWS_DETAIL,
    TEMPLATE_LIVE_ROWS_DETAIL,
    refuse_lock_timeout,
    refuse_while_live_rows,
    set_lock_timeout,
)
from app.services.network_card import (
    NETWORK_CARD_DELETE_DETAIL,
    NETWORK_CARD_TEMPLATE_ID,
    validate_port_template,
)

logger = logging.getLogger(__name__)


def _integrity_kind(exc: IntegrityError) -> str:
    """Classify an IntegrityError by its SQLSTATE alone (``db_refusal.sqlstate_of``:
    asyncpg's, or SQLite's extended error code mapped to the same classes), never
    its text. Returns "unique", "foreign_key", or "unknown"; the caller maps each to
    a distinct HTTP response so a foreign-key failure is never reported as a name
    conflict.
    """
    sqlstate = sqlstate_of(exc)
    if sqlstate == UNIQUE_VIOLATION:
        return "unique"
    if sqlstate == FOREIGN_KEY_VIOLATION:
        return "foreign_key"
    return "unknown"


def template_name_taken_detail(name: str) -> str:
    """The one sentence for a template name another template has."""
    return f"Template with name '{name}' already exists"


def _integrity_http_error(exc: IntegrityError, name: str) -> HTTPException:
    """Map a template-write IntegrityError to an accurate HTTPException.

    A unique-name collision keeps the historical 409 wording. A foreign-key
    failure (a referenced driver or hypervisor row absent at insert time)
    returns 422, matching the phase 1 validation layer's 422 for a referenced
    row that does not exist. Anything unclassified gets a safe generic 409 that
    does not claim a name conflict.
    """
    kind = _integrity_kind(exc)
    if kind == "foreign_key":
        return HTTPException(
            status_code=422,
            detail="Referenced hypervisor or driver does not exist",
        )
    if kind == "unique":
        return HTTPException(status_code=409, detail=template_name_taken_detail(name))
    return HTTPException(
        status_code=409,
        detail="Template violates a database constraint",
    )


async def _validate_driver_connection_type(
    db: AsyncSession, template_type: str, driver_id: uuid.UUID | None
) -> None:
    """Enforce the connection-type contract between a template and its driver.

    A dynamic template's driver is a recipe and must be a Hypervisor package; a
    device template's driver must not be (a device driver configures hardware,
    not a hypervisor). Port templates have no driver and are unaffected. A
    missing driver row is left to the caller's own not-found handling.
    """
    if driver_id is None:
        return
    if template_type not in ("device", "dynamic"):
        return
    result = await db.execute(select(DriverPackage).where(DriverPackage.id == driver_id))
    driver = result.scalar_one_or_none()
    if driver is None:
        return
    is_hypervisor = driver.connection_type == ConnectionType.HYPERVISOR.value
    if template_type == "dynamic" and not is_hypervisor:
        raise HTTPException(
            status_code=422,
            detail="Dynamic templates require a Hypervisor-type driver",
        )
    if template_type == "device" and is_hypervisor:
        raise HTTPException(
            status_code=422,
            detail="Device templates cannot use a Hypervisor-type driver",
        )


def _validate_driver_and_hypervisor_presence(
    template_type: str, driver_id: uuid.UUID | None, hypervisor_id: uuid.UUID | None
) -> None:
    """The create-time presence rules of TemplateCreate.validate_sections, as a
    422 with the same words, for a template update's merged driver and
    hypervisor (issue #1018)."""
    message = None
    if hypervisor_id is not None and template_type != "dynamic":
        message = "hypervisor_id is only valid on dynamic templates"
    elif driver_id is not None and template_type not in ("device", "dynamic"):
        message = "driver_id is only valid on device or dynamic templates"
    elif template_type == "device" and driver_id is None:
        message = "Device templates must have a driver"
    elif template_type == "dynamic" and driver_id is None:
        message = "Dynamic templates must have a driver"
    elif template_type == "dynamic" and hypervisor_id is None:
        message = "Dynamic templates must have a hypervisor"
    if message is not None:
        raise HTTPException(status_code=422, detail=message)


async def list_templates(
    db: AsyncSession,
    template_type: str | None = None,
    skip: int = 0,
    limit: int = 50,
    visible_dynamic_hypervisor_ids: set[uuid.UUID] | None = None,
) -> tuple[list[DeviceTemplate], int]:
    """List templates, newest first.

    `visible_dynamic_hypervisor_ids` is the dynamic-template gate (issue #1053):
    None lists every template (an admin); a set keeps every non-dynamic template
    and only the dynamic templates whose hypervisor is in the set, in SQL, so
    `total` counts what the caller may see.
    """
    # Newest first, then id ascending (issue #1589): rows written in one transaction
    # share created_at, and offset pages over a tie need the id to be disjoint.
    query = select(DeviceTemplate).order_by(DeviceTemplate.created_at.desc(), DeviceTemplate.id)
    if template_type:
        query = query.where(DeviceTemplate.template_type == template_type)
    if visible_dynamic_hypervisor_ids is not None:
        query = query.where(
            or_(
                DeviceTemplate.template_type != "dynamic",
                DeviceTemplate.hypervisor_id.in_(list(visible_dynamic_hypervisor_ids)),
            )
        )

    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar() or 0

    query = query.offset(skip).limit(limit)
    result = await db.execute(query)
    return list(result.scalars().all()), total


async def get_template(db: AsyncSession, template_id: uuid.UUID) -> DeviceTemplate | None:
    result = await db.execute(select(DeviceTemplate).where(DeviceTemplate.id == template_id))
    return result.scalar_one_or_none()


async def create_template(
    db: AsyncSession, data: TemplateCreate, *, created_by: uuid.UUID
) -> DeviceTemplate:
    """Store a new template. The one place that inserts one for a request; `created_by` is
    the account of the request's validated token, and no later write changes it
    (INV-TPL-30)."""
    await _validate_driver_connection_type(db, data.template_type, data.driver_id)
    if data.port_template_id is not None:
        await validate_port_template(db, data.port_template_id)
    template = DeviceTemplate(
        name=data.name,
        template_type=data.template_type,
        driver_id=data.driver_id,
        hypervisor_id=data.hypervisor_id,
        port_template_id=data.port_template_id,
        exclusive=data.exclusive,
        icon=data.icon,
        description=data.description,
        vendor=(data.vendor or "unknown"),
        model=(data.model or "unknown"),
        part_number=data.part_number,
        sections=[s.model_dump() for s in data.sections],
        poll_interval_seconds=data.poll_interval_seconds,
        created_by=created_by,
    )
    db.add(template)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise _integrity_http_error(exc, data.name)
    # Read back: another request may have deleted the template since the commit
    # (issue #1829); the answer is then the unknown template's.
    stored = await read_committed(db, DeviceTemplate, template.id)
    if stored is None:
        raise HTTPException(status_code=404, detail="Template not found")
    return stored


def stored_field_keys(sections: list | None) -> list[str]:
    """Every field key of stored `sections`, in every section, each once, in order. A
    malformed section or field is skipped (`defined_field_types`), so sections that do
    not name their fields never stop the update that replaces them (INV-TPL-34)."""
    return list(defined_field_types(sections))


def _refuse_added_field_keys(
    template: DeviceTemplate, data: TemplateUpdate, row_keys: Collection[str] = ()
) -> None:
    """422 when the new sections add a field key that create would refuse (#1785, #1802).

    Three rules are checked here rather than in the update schema: a key ending in a
    newline and a key the driver's context reserves (INV-TPL-5), and a key that differs
    only in case from another key of the new sections (INV-TPL-32). A key the stored
    sections already hold, in any section, compared exactly, is not an added key: a
    template stored before those rules keeps loading and stays editable, a pair of
    stored keys that differ only in case may be kept, and an edit can rename a key
    away. An added key is refused with the create path's words, in that order of rules.
    `row_keys`, given for a template whose stored sections do not name its fields
    (INV-TPL-35), are the keys its devices and ports store, no added keys either.
    """
    stored = {*stored_field_keys(template.sections), *row_keys}
    keys = section_field_keys(data.sections)
    added = [key for key in keys if key not in stored]
    invalid = [key for key in added if not field_key_is_valid(key)]
    if invalid:
        raise HTTPException(status_code=422, detail=field_key_characters_detail(invalid))
    refused = reserved_field_keys(added, template.template_type)
    if refused:
        raise HTTPException(status_code=422, detail=reserved_field_keys_detail(refused))
    colliding = case_colliding_field_keys(keys, template.template_type, added=set(added))
    if colliding:
        raise HTTPException(status_code=422, detail=case_colliding_field_keys_detail(colliding))


# INV-TPL-31: the one refusal text of a dynamic template update that does not keep a
# password field while instance devices of the template exist.
PASSWORD_FIELD_IN_USE_DETAIL = (
    "A password field of a dynamic template cannot be removed, renamed, or retyped "
    "while instance devices of the template exist; wait for those instances to be "
    "torn down, or end the reservations that hold them, then edit the template"
)


# INV-TPL-33: the refusal texts of a dynamic template update that changes its recipe
# driver or its hypervisor while instance devices of the template exist. Fixed text:
# no driver, hypervisor, or upstream name.
DRIVER_IN_USE_DETAIL = (
    "The driver of a dynamic template cannot be changed while instance devices of the "
    "template exist; wait for those instances to be torn down, or end the reservations "
    "that hold them, then edit the template"
)
HYPERVISOR_IN_USE_DETAIL = (
    "The hypervisor of a dynamic template cannot be changed while instance devices of "
    "the template exist; wait for those instances to be torn down, or end the "
    "reservations that hold them, then edit the template"
)


async def _instance_device_count(db: AsyncSession, template_id: uuid.UUID) -> int:
    """Every device row of the template, the count INV-TPL-19 makes. On a dynamic
    template each such row is an instance device (the admin create refuses a dynamic
    template, INV-DYN-8), and teardown deletes it (INV-DYN-7)."""
    count = await db.execute(
        select(func.count()).select_from(Device).where(Device.template_id == template_id)
    )
    return count.scalar() or 0


async def _refuse_recipe_change_with_instances(
    db: AsyncSession, template: DeviceTemplate, update_data: dict
) -> None:
    """409 when an update of a dynamic template changes its `driver_id` or its
    `hypervisor_id` while any instance of the template exists (INV-TPL-33).

    Teardown of an instance loads the template's current driver (execution's ledger
    row does not keep it) and acts on the hypervisor the row names, which a
    hypervisor delete may remove once no template references it (INV-HYP-7); so
    neither may change while an instance of the template exists. A body that names
    the field with the value `template` holds is not a change. `template` is the row
    read `FOR UPDATE` (`_lock_template_row`), so the comparison and the counts are of
    the values stored once the lock is held. With both fields changed the driver's
    text is the answer.

    Two counts, in this order: the template's instance devices (409 `DRIVER_IN_USE_DETAIL`
    or `HYPERVISOR_IN_USE_DETAIL`, no call made), then, only when that is 0, execution's
    live ledger rows of the template (`refuse_while_live_rows`: 409
    `DRIVER_LIVE_ROWS_DETAIL` or `HYPERVISOR_LIVE_ROWS_DETAIL`, 503 when execution
    cannot answer; issue #2004). The row lock is held across the ask and until the
    update commits, so a create whose row execution did not count reads the changed
    template before any recipe step (DYN-HOLD-3).
    """
    if template.template_type != DYNAMIC_TEMPLATE_TYPE:
        return
    detail = live_detail = None
    if "driver_id" in update_data and update_data["driver_id"] != template.driver_id:
        detail, live_detail = DRIVER_IN_USE_DETAIL, DRIVER_LIVE_ROWS_DETAIL
    elif "hypervisor_id" in update_data and update_data["hypervisor_id"] != template.hypervisor_id:
        detail, live_detail = HYPERVISOR_IN_USE_DETAIL, HYPERVISOR_LIVE_ROWS_DETAIL
    if detail is None:
        return
    if await _instance_device_count(db, template.id):
        raise HTTPException(status_code=409, detail=detail)
    await refuse_while_live_rows(live_detail, template_id=template.id)


async def _refuse_password_field_change_with_instances(
    db: AsyncSession, template: DeviceTemplate, data: TemplateUpdate
) -> None:
    """409 when an update of a dynamic template does not keep one of its password
    fields while any instance device of the template exists (INV-TPL-31).

    `password_keys_not_kept` decides what counts: a stored password field's key that
    the new sections no longer define, exactly, as a field that counts as `password`
    (removed, renamed, re-cased, or retyped). An instance device is any device row of
    the template: teardown deletes the row (`delete_dynamic_instance_device`), so a
    row that exists is a live instance, the same count `delete_template` makes.
    The caller holds the template row `FOR UPDATE` (`_lock_template_row`), so an
    instance create, which reads the row `FOR SHARE`, either committed before the
    count or reads the updated row.
    """
    if template.template_type != DYNAMIC_TEMPLATE_TYPE:
        return
    new_sections = [section.model_dump() for section in data.sections]
    if not password_keys_not_kept(template.sections, new_sections):
        return
    if await _instance_device_count(db, template.id):
        raise HTTPException(status_code=409, detail=PASSWORD_FIELD_IN_USE_DETAIL)


# INV-TPL-35: the 409 of an update whose new sections leave out a field that the
# template's devices or ports store. The missing keys follow, sorted.
UNDEFINED_ROW_FIELDS_DETAIL_PREFIX = (
    "The devices and ports of this template store fields that the new sections do not "
    "define; define each one, with the type password for a password, then save the "
    "template again. Missing: "
)
# Rows fetched at a time by `_row_field_keys`, so its memory does not grow with the rows.
ROW_FIELD_KEYS_BATCH = 500


async def _row_field_keys(db: AsyncSession, template_id: uuid.UUID) -> dict[str, bool]:
    """Each key the template's devices and ports store in `field_data`, with whether any
    of them stores a value under it. Null and an empty text, list, or object are no
    value; `0` and `false` are values. Only the keys are kept, no value."""
    keys: dict[str, bool] = {}
    for model in (Device, Port):
        rows = await db.stream_scalars(
            select(model.field_data)
            .where(model.template_id == template_id)
            .execution_options(yield_per=ROW_FIELD_KEYS_BATCH)
        )
        async for field_data in rows:
            if not isinstance(field_data, dict):
                continue
            for key, value in field_data.items():
                keys[key] = keys.get(key, False) or value not in (None, "", [], {})
    return keys


def _refuse_undefined_row_fields(row_keys: dict[str, bool], data: TemplateUpdate) -> None:
    """409 when the new sections do not define a field that a device or a port of the
    template stores a value under (INV-TPL-35), naming the missing keys, never a value.

    A key is defined when the new sections hold it in the same or another case
    (`any_case_match`). A key no template can define, one outside a field key's
    character set, is an attribute a recipe returned (INV-DYN-3) and is not asked for.
    """
    defined = any_case_match(section_field_keys(data.sections))
    missing = sorted(
        key
        for key, holds_value in row_keys.items()
        if holds_value and field_key_is_valid(key.removesuffix("\n")) and not defined(key)
    )
    if missing:
        named = ", ".join(key if field_key_is_valid(key) else repr(key) for key in missing)
        raise HTTPException(status_code=409, detail=UNDEFINED_ROW_FIELDS_DETAIL_PREFIX + named)


async def _lock_template_row(db: AsyncSession, template_id: uuid.UUID) -> DeviceTemplate | None:
    """Read the template row again `FOR UPDATE`, its stored values refreshed; None
    when the row is gone.

    A dynamic template update with sections, or whose body names `driver_id` or
    `hypervisor_id`, takes it before it reads the instance count (INV-TPL-31,
    INV-TPL-33), and a dynamic template delete before its counts (INV-TPL-19):
    `create_dynamic_instance_device` reads the same row `FOR SHARE` before it
    validates and stores an instance, and execution's hold read
    (`live_ledger.hold_recipe`) after it commits a ledger row, so they are serialized
    on that row, each taking it before any other row. Every lock wait of the
    transaction from here on is bounded by ADMIN_LOCK_TIMEOUT_MS; a wait past it answers
    409 `ROW_BUSY_DETAIL` (issues #2004, #2005). SQLite has no row locks and ignores
    the clause.
    """
    await set_lock_timeout(db, ADMIN_LOCK_TIMEOUT_MS)
    try:
        result = await db.execute(
            select(DeviceTemplate)
            .where(DeviceTemplate.id == template_id)
            .with_for_update(of=DeviceTemplate)
            .execution_options(populate_existing=True)
        )
    except DBAPIError as exc:
        await refuse_lock_timeout(db, exc)
        raise
    return result.scalar_one_or_none()


async def report_stored_field_keys(session_factory) -> None:
    """Log one warning per stored template for each field key rule it breaks.

    Run once at startup. A `device` or `dynamic` template stored before the rules may
    hold a key the driver's context reserves (INV-TPL-5, #1785) or two keys that
    differ only in case (INV-TPL-32, #1802); each such template gets one WARNING per
    rule, naming its id, its type, and the keys, never a value. Nothing is changed. A
    template of any type whose stored sections do not name its fields
    (`sections_name_their_fields`: null, empty, or not sections of fields) is skipped
    with one WARNING naming its id, and the check goes on to the next.
    A failure to read the templates at all (a database error) is logged
    by its class name and ends the check. Startup never fails because of it.
    """
    try:
        async with session_factory() as db:
            rows = (
                await db.execute(
                    select(
                        DeviceTemplate.id, DeviceTemplate.template_type, DeviceTemplate.sections
                    ).order_by(DeviceTemplate.id)
                )
            ).all()
    except Exception as exc:
        logger.warning(
            "Stored field key check skipped (%s)",
            type(exc).__name__,
            extra={"action": "template_field_keys_check_skipped"},
        )
        return
    for template_id, template_type, sections in rows:
        if not sections_name_their_fields(sections):
            logger.warning(
                "Stored field key check skipped template %s "
                "(its stored sections do not name its fields)",
                template_id,
                extra={
                    "action": "template_field_keys_unreadable",
                    "template_id": str(template_id),
                },
            )
            continue
        keys = stored_field_keys(sections)
        reserved = reserved_field_keys(keys, template_type)
        colliding = case_colliding_field_keys(keys, template_type)
        if reserved:
            logger.warning(
                "Template %s (%s) holds field keys reserved for driver context: %s",
                template_id,
                template_type,
                ", ".join(reserved),
                extra={
                    "action": "template_reserved_field_keys",
                    "template_id": str(template_id),
                    "template_type": template_type,
                    "field_keys": reserved,
                },
            )
        if colliding:
            logger.warning(
                "Template %s (%s) holds field keys that differ only in case: %s",
                template_id,
                template_type,
                "; ".join(", ".join(group) for group in colliding),
                extra={
                    "action": "template_case_colliding_field_keys",
                    "template_id": str(template_id),
                    "template_type": template_type,
                    "field_keys": colliding,
                },
            )


async def _judge_merged_references(
    db: AsyncSession, template: DeviceTemplate, update_data: dict
) -> None:
    """The create-time rules of the driver, the hypervisor, and the port template
    (TemplateCreate's validate_sections plus the type rules), on the MERGED result of an
    update that names one of them, so an update cannot clear a device template's driver or
    a dynamic template's hypervisor, or attach a hypervisor or a port template to a
    non-dynamic template (issue #1018). template_type is immutable after create. A new
    driver also leaves a device of the template the switch a hypervisor names it as."""
    if "driver_id" in update_data or "hypervisor_id" in update_data:
        driver_id = update_data.get("driver_id", template.driver_id)
        hypervisor_id = update_data.get("hypervisor_id", template.hypervisor_id)
        _validate_driver_and_hypervisor_presence(template.template_type, driver_id, hypervisor_id)
        await _validate_driver_connection_type(db, template.template_type, driver_id)
        if template.template_type == "device" and driver_id != template.driver_id:
            driver = await db.get(DriverPackage, driver_id)
            if driver is not None:
                await refuse_ending_a_switch(
                    db,
                    driver.connection_type,
                    TEMPLATE_GIVES_A_SWITCH_DETAIL,
                    template_id=template.id,
                )
    if update_data.get("port_template_id") is not None:
        if template.template_type != DYNAMIC_TEMPLATE_TYPE:
            raise HTTPException(status_code=422, detail=PORT_TEMPLATE_ON_DYNAMIC_ONLY_MESSAGE)
        await validate_port_template(db, update_data["port_template_id"])


async def update_template(
    db: AsyncSession,
    template_id: uuid.UUID,
    data: TemplateUpdate,
    modified_by: uuid.UUID | None = None,
) -> DeviceTemplate | None:
    template = await get_template(db, template_id)
    if not template:
        return None
    update_data = data.model_dump(exclude_unset=True)
    names_recipe = "driver_id" in update_data or "hypervisor_id" in update_data
    # A dynamic template update that may be refused for its instances (INV-TPL-31,
    # INV-TPL-33) takes the row FOR UPDATE first and judges the values stored once it
    # holds it, so an instance create is counted or reads the updated row.
    if template.template_type == DYNAMIC_TEMPLATE_TYPE and (
        data.sections is not None or names_recipe
    ):
        template = await _lock_template_row(db, template_id)
        if template is None:
            return None
    await _judge_merged_references(db, template, update_data)
    # Only sections that do not name the template's fields make the update read its
    # devices and ports (INV-TPL-35).
    row_keys: dict[str, bool] = {}
    if data.sections is not None:
        if not sections_name_their_fields(template.sections):
            row_keys = await _row_field_keys(db, template_id)
        _refuse_added_field_keys(template, data, row_keys)
    if names_recipe:
        await _refuse_recipe_change_with_instances(db, template, update_data)
    if data.sections is not None:
        await _refuse_password_field_change_with_instances(db, template, data)
        _refuse_undefined_row_fields(row_keys, data)
    if modified_by is not None:
        template.modified_by = modified_by
    if "sections" in update_data and update_data["sections"] is not None:
        update_data["sections"] = [s.model_dump() for s in data.sections]
    # Read before the commit: a rollback expires the row, and reading an expired
    # attribute afterwards would load it outside the async context (a 500 in
    # place of the refusal, issue #1654).
    conflict_name = data.name or template.name
    for field, value in update_data.items():
        setattr(template, field, value)
    # The template can be deleted by another request after the read above: the
    # UPDATE then changes no row, or the read-back finds none, and the answer is the
    # unknown template's (issue #1829).
    try:
        await db.commit()
    except StaleDataError:
        await db.rollback()
        return None
    except IntegrityError as exc:
        await db.rollback()
        raise _integrity_http_error(exc, conflict_name)
    except DBAPIError as exc:
        # A foreign key check of the UPDATE that waited past the lock timeout the
        # locked path set (`_lock_template_row`).
        await refuse_lock_timeout(db, exc)
        raise
    return await read_committed(db, DeviceTemplate, template_id)


# The 409 details of a template delete while a device or a port references it.
TEMPLATE_DEVICES_DETAIL = "Cannot delete template: devices still reference it"
TEMPLATE_PORTS_DETAIL = "Cannot delete template: ports still reference it"
TEMPLATE_NAMED_DETAIL = "Cannot delete template: dynamic templates still name it for their ports"


async def _refuse_while_referenced(db: AsyncSession, template_id: uuid.UUID) -> None:
    """The reference counts of a template delete (INV-TPL-19): devices first, then ports,
    then the dynamic templates that name it as their port template."""
    device_count = (
        await db.execute(
            select(func.count()).select_from(Device).where(Device.template_id == template_id)
        )
    ).scalar()
    if device_count:
        raise HTTPException(status_code=409, detail=TEMPLATE_DEVICES_DETAIL)
    port_count = (
        await db.execute(
            select(func.count()).select_from(Port).where(Port.template_id == template_id)
        )
    ).scalar()
    if port_count:
        raise HTTPException(status_code=409, detail=TEMPLATE_PORTS_DETAIL)
    naming = await db.execute(
        select(DeviceTemplate.id).where(DeviceTemplate.port_template_id == template_id).limit(1)
    )
    if naming.first() is not None:
        raise HTTPException(status_code=409, detail=TEMPLATE_NAMED_DETAIL)


async def delete_template(db: AsyncSession, template_id: uuid.UUID) -> bool:
    template = await get_template(db, template_id)
    if not template:
        return False
    if template_id == NETWORK_CARD_TEMPLATE_ID:
        raise HTTPException(status_code=409, detail=NETWORK_CARD_DELETE_DETAIL)
    if template.template_type == DYNAMIC_TEMPLATE_TYPE:
        # A dynamic template is held FOR UPDATE from before its counts until the DELETE
        # commits, and asked of execution after the device and port counts (INV-TPL-19,
        # issue #2005): a create whose ledger row execution did not count finds the
        # template gone before any recipe step (DYN-HOLD-3).
        template = await _lock_template_row(db, template_id)
        if template is None:
            return False
        await _refuse_while_referenced(db, template_id)
        await refuse_while_live_rows(TEMPLATE_LIVE_ROWS_DETAIL, template_id=template_id)
    else:
        await _refuse_while_referenced(db, template_id)
    # One DELETE statement, then the commit (issue #1829). A device or port committed
    # by another request after the counts above makes the foreign key refuse the
    # delete, at the statement or at the commit; that is answered as the counts
    # answer, read again after the rollback. Only a foreign-key refusal (SQLSTATE
    # 23503) is "still referenced"; any other refusal propagates.
    try:
        gone = await db.execute(
            delete(DeviceTemplate)
            .where(DeviceTemplate.id == template_id)
            .execution_options(synchronize_session=False)
        )
        if not gone.rowcount:
            # Another delete committed after the read above.
            await db.rollback()
            return False
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if sqlstate_of(exc) != FOREIGN_KEY_VIOLATION:
            raise
        await _refuse_while_referenced(db, template_id)
        # The reference was removed again before the counts ran.
        raise HTTPException(status_code=409, detail=TEMPLATE_DEVICES_DETAIL) from exc
    except DBAPIError as exc:
        # A foreign key check of the DELETE that waited past the dynamic path's lock
        # timeout.
        await refuse_lock_timeout(db, exc)
        raise
    return True
