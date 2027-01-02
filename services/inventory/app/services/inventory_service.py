import logging
import uuid
from collections.abc import Sequence
from decimal import Decimal
from typing import Any, NamedTuple

from fastapi import HTTPException
from herd_common.connection_types import DUT_CONNECTION_TYPES
from herd_common.field_masking import sections_name_their_fields
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from app.models.device import Device, DeviceStatus, TopologyType
from app.models.driver_package import DriverPackage
from app.models.port import Port
from app.models.template import DeviceTemplate
from app.schemas.device import DEVICE_NAME_MAX_LENGTH, DeviceCreate, DeviceUpdate
from app.services.db_refusal import (
    FOREIGN_KEY_VIOLATION,
    UNIQUE_VIOLATION,
    read_committed,
    sqlstate_of,
)
from app.services.device_group_service import add_device_to_no_pool
from app.services.hypervisor_switch import refuse_delete_of_a_switch
from app.services.network_card import port_template_for

logger = logging.getLogger(__name__)

# A device create or update the database refused for anything but a taken name.
DEVICE_CONSTRAINT_DETAIL = "Device violates a database constraint"


def device_name_taken_detail(name: str) -> str:
    """The one sentence for a device name another device has."""
    return f"Device with name '{name}' already exists"


def _device_write_refused(exc: IntegrityError, name: str) -> HTTPException:
    """The answer to an integrity error on a device create or update (INV-DEV-11),
    classified by its SQLSTATE alone (``db_refusal.sqlstate_of``), never its text.

    A unique violation is a taken name: the name is the only unique column these
    writes set (``request_id`` is NULL on ``create_device`` and no update changes
    it, and the id is generated). Any other refusal (a template deleted after the
    check, a NOT NULL, a CHECK, or one a trigger raises) answers the fixed generic
    detail, naming no constraint and no statement; the log line names the SQLSTATE
    only.
    """
    sqlstate = sqlstate_of(exc)
    if sqlstate == UNIQUE_VIOLATION:
        return HTTPException(status_code=409, detail=device_name_taken_detail(name))
    logger.warning("device write refused by the database: sqlstate=%s", sqlstate or "none")
    return HTTPException(status_code=409, detail=DEVICE_CONSTRAINT_DETAIL)


def _same_number(stored: int | float, sent: int | float) -> bool:
    """True when `sent` is one of the forms of `stored` a client's JSON round trip gives
    back, and no other number: (i) `stored` itself, by exact value (`8` is `8.0`);
    (ii) the IEEE double nearest it, exactly; (iii) an integer equal to the text a
    browser writes for that double. A browser reads every JSON number as a double and
    `JSON.stringify` writes a whole one below 1e21 as the SHORTEST digits that read back
    as that double, padded with zeros, which Python's `repr` of the double also gives:
    2**63 - 1 comes back as 9223372036854776000, neither the integer nor its nearest
    double. So a stored 2**53 + 1 takes 2**53 (its nearest double) and a stored 2**53
    is not 2**53 + 1: that double's shortest digits are 9007199254740992, so (iii) adds
    nothing for it. A client that sends a DIFFERENT number is refused, even one a double
    cannot tell apart from the stored one, since (ii) and (iii) compare `sent` exactly.
    An integer past the double range (about 1.8e308) has no double and is taken only
    exactly."""
    if sent == stored:
        return True
    try:
        nearest = float(stored)
    except OverflowError:
        return False
    if sent == nearest:
        return True
    return (
        isinstance(sent, int)
        and nearest.is_integer()
        and abs(nearest) < 1e21
        and sent == int(Decimal(repr(nearest)))
    )


def _same_json(stored: Any, sent: Any) -> bool:
    """True when `sent` is the JSON value `stored` as a client sends it back after a
    JSON round trip (INV-FIELD-9): the same JSON type, object keys, and list order, with
    strings, booleans, and null equal, and numbers judged by `_same_number`, so `8` is
    `8.0` while `true` is never `1` (Python's `True == 1` is not used). The walk goes
    only as deep as both values nest, so a deep stored value costs no more than the
    request's own bounded one."""
    if isinstance(stored, bool) or isinstance(sent, bool):
        return isinstance(stored, bool) and isinstance(sent, bool) and stored == sent
    if isinstance(stored, (int, float)) and isinstance(sent, (int, float)):
        return _same_number(stored, sent)
    if isinstance(stored, dict) and isinstance(sent, dict):
        return stored.keys() == sent.keys() and all(
            _same_json(stored[key], sent[key]) for key in stored
        )
    if isinstance(stored, list) and isinstance(sent, list):
        return len(stored) == len(sent) and all(
            _same_json(item, other) for item, other in zip(stored, sent, strict=True)
        )
    if isinstance(stored, str) and isinstance(sent, str):
        return stored == sent
    return stored is None and sent is None


def _defined_fields(template: DeviceTemplate) -> dict[str, dict]:
    """The template's field definitions by key, in order. A template whose stored
    sections do not name its fields (INV-TPL-34) defines none."""
    if not sections_name_their_fields(template.sections):
        return {}
    return {field["key"]: field for section in template.sections for field in section["fields"]}


def _is_empty(value: Any) -> bool:
    return value is None or value == ""


def _fill_defaults(fields: dict[str, dict], field_data: dict[str, Any]) -> None:
    """Give each missing or empty field of `field_data` its definition's default."""
    for key, defn in fields.items():
        if _is_empty(field_data.get(key)) and defn.get("default") is not None:
            field_data[key] = defn["default"]


def validate_field_data(
    template: DeviceTemplate,
    field_data: dict[str, Any],
    allow_unknown: bool = False,
    stored: dict[str, Any] | None = None,
) -> None:
    """Validate field_data against the template's section/field definitions.

    allow_unknown is set only on the internal dynamic-instance create path: a
    recipe's create_instance result contributes instance attributes (management
    address, instance ref, etc.) that are not template fields, so unknown keys
    must be tolerated there. Every other caller rejects unknown keys, except
    that an update (which passes the row's `stored` field_data) may carry a key
    the template does not define with the value the row already stores under it,
    as a client sends it back (`_same_json`): the template changed after the value
    was written, and the update keeps it, writing the stored value, not the sent
    spelling, into `field_data`. An update that leaves such a key out removes it.
    A template whose stored sections do not name its fields (INV-TPL-34) defines none.
    """
    all_fields = _defined_fields(template)

    # Check for unknown keys
    if not allow_unknown:
        kept = stored or {}
        undefined = set(field_data.keys()) - set(all_fields.keys())
        unknown = {
            key
            for key in undefined
            if key not in kept or not _same_json(kept[key], field_data[key])
        }
        if unknown:
            raise HTTPException(
                status_code=422,
                detail=f"Unknown fields: {', '.join(sorted(unknown))}",
            )
        # A key sent back as a client's JSON round trip gives it (`8` for a stored
        # `8.0`) keeps the stored value, so a save never changes its stored form.
        for key in undefined:
            field_data[key] = kept[key]

    _fill_defaults(all_fields, field_data)

    for key, defn in all_fields.items():
        value = field_data.get(key)

        # Required check
        if defn.get("required") and _is_empty(value):
            raise HTTPException(
                status_code=422,
                detail=f"Required field missing: {key}",
            )

        if _is_empty(value):
            continue

        # Type check
        ftype = defn["type"]
        if ftype in ("string", "password") and not isinstance(value, str):
            raise HTTPException(
                status_code=422,
                detail=f"Field '{key}' must be a string",
            )
        if ftype == "number" and (isinstance(value, bool) or not isinstance(value, (int, float))):
            raise HTTPException(
                status_code=422,
                detail=f"Field '{key}' must be a number",
            )
        if ftype == "boolean" and not isinstance(value, bool):
            raise HTTPException(
                status_code=422,
                detail=f"Field '{key}' must be a boolean",
            )
        if ftype == "dropdown":
            options = defn.get("options", [])
            if value not in options:
                raise HTTPException(
                    status_code=422,
                    detail=f"Field '{key}' must be one of: {', '.join(str(o) for o in options)}",
                )


async def list_devices(
    db: AsyncSession,
    template_id: uuid.UUID | None = None,
    topology_type: TopologyType | None = None,
    status: DeviceStatus | None = None,
    skip: int = 0,
    limit: int = 100,
    visible_device_ids: set[uuid.UUID] | None = None,
    dut_only: bool = False,
    search: str | None = None,
) -> tuple[list[Device], int]:
    query = select(Device)
    if template_id:
        query = query.where(Device.template_id == template_id)
    if topology_type:
        query = query.where(Device.topology_type == topology_type)
    if status:
        query = query.where(Device.status == status)
    if visible_device_ids is not None:
        query = query.where(Device.id.in_(visible_device_ids))
    if dut_only:
        dut_template_ids = (
            select(DeviceTemplate.id)
            .outerjoin(DriverPackage, DeviceTemplate.driver_id == DriverPackage.id)
            .where(DriverPackage.connection_type.in_(DUT_CONNECTION_TYPES))
        )
        query = query.where(Device.template_id.in_(dut_template_ids))
    # The text is trimmed, and autoescape makes `%`, `_`, and a backslash in it literal
    # on Postgres and SQLite, as in cabling's and reservations' lists (issue #2291).
    term = (search or "").strip()
    if term:
        query = query.where(Device.name.icontains(term, autoescape=True))

    from sqlalchemy import func

    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar() or 0

    # Newest first, then id ascending (issue #1589): rows written in one transaction
    # share created_at, and offset pages over a tie need the id to be disjoint.
    query = query.order_by(Device.created_at.desc(), Device.id).offset(skip).limit(limit)
    result = await db.execute(query)
    return list(result.unique().scalars().all()), total


def resolve_poll_interval(own: int | None, inherited: int | None) -> int | None:
    """A device's poll interval: its own value, else its template's, else none. THE one
    resolution (INV-POLL-3): the registry route, the device reads, and the internal batch
    answer all take it from here, so no two of them can name different intervals for one
    device (issue #2216). A stored value is given as it is, one below the floor included
    (only a direct database change leaves one); execution skips such a value."""
    return own if own is not None else inherited


def resolved_poll_interval(device: Device) -> int | None:
    """`resolve_poll_interval` of a loaded device, whose template is loaded with it."""
    inherited = device.template.poll_interval_seconds if device.template else None
    return resolve_poll_interval(device.poll_interval_seconds, inherited)


async def get_device(db: AsyncSession, device_id: uuid.UUID) -> Device | None:
    result = await db.execute(select(Device).where(Device.id == device_id))
    return result.unique().scalar_one_or_none()


async def get_devices_by_ids(db: AsyncSession, device_ids: list[uuid.UUID]) -> list[Device]:
    result = await db.execute(select(Device).where(Device.id.in_(device_ids)))
    return list(result.unique().scalars().all())


async def create_device(
    db: AsyncSession,
    data: DeviceCreate,
    created_by: uuid.UUID | None = None,
    created_by_name: str | None = None,
) -> Device:
    # Fetch template and validate field_data
    result = await db.execute(select(DeviceTemplate).where(DeviceTemplate.id == data.template_id))
    template = result.scalar_one_or_none()
    if not template:
        raise HTTPException(status_code=422, detail="Template not found")
    if template.template_type != "device":
        raise HTTPException(status_code=422, detail="Template is not a device template")
    if template.vendor == "unknown" or template.model == "unknown":
        raise HTTPException(
            status_code=422,
            detail=(
                f"Template '{template.name}' has unknown hardware identity. "
                "An admin must set vendor and model on this template before "
                "more devices can be created from it."
            ),
        )
    validate_field_data(template, data.field_data)

    device = await _store_new_device(
        db, Device(**data.model_dump(), created_by=created_by, created_by_name=created_by_name)
    )
    if device is None:
        raise HTTPException(status_code=409, detail=device_name_taken_detail(data.name))
    return device


async def _store_new_device(db: AsyncSession, device: Device) -> Device | None:
    """THE one place a device is stored: its row, the ports it was given (a dynamic
    instance's, INV-DYN-13), and its "No Pool" membership in one transaction, all or none
    (issue #2599, INV-DEV-4). Every creator comes here.

    Returns the device read back after the commit, or None when its insert hit a unique
    violation (its name, or its request_id, is taken; classified by the SQLSTATE alone,
    `db_refusal.sqlstate_of`). Any other integrity error of the insert is the generic
    refusal (`_device_write_refused`, INV-DEV-11). A failure of the membership, of the
    read, or of the commit propagates as raised. In each of these cases the transaction
    is rolled back first and no device is stored; only a connection lost while the
    commit is under way leaves it open which of the two, all or none, it was.

    The device is loaded, template included, before the commit: what the answer needs is
    then in hand before the create is final."""
    name = device.name
    db.add(device)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        if sqlstate_of(exc) == UNIQUE_VIOLATION:
            return None
        raise _device_write_refused(exc, name) from exc
    try:
        await add_device_to_no_pool(db, device.id)
        await db.refresh(device)
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return await _read_back_created_device(db, device)


async def _read_back_created_device(db: AsyncSession, device: Device) -> Device:
    """The answer of a create whose commit is done: the stored row, or the unknown
    device's 404 when another request deleted it since (issue #1829).

    A read-back that fails is not a create that failed: the device is stored, so the
    answer is the device as this create stored it, never a failure (issue #2599). The
    session is closed, which detaches that device with its values and ends the failed
    transaction, and it begins a new one at its next use (the next row of an import)."""
    try:
        stored = await read_committed(db, Device, device.id)
    except Exception as exc:
        logger.warning("read-back of a created device failed: %s", type(exc).__name__)
        await db.close()
        return device
    if stored is None:
        raise HTTPException(status_code=404, detail="Device not found")
    return stored


async def update_device(
    db: AsyncSession,
    device_id: uuid.UUID,
    data: DeviceUpdate,
    modified_by: uuid.UUID | None = None,
    modified_by_name: str | None = None,
) -> Device | None:
    device = await get_device(db, device_id)
    if not device:
        return None
    update_data = data.model_dump(exclude_unset=True)

    # Validate field_data if provided. Nothing is set on the device before this read: a
    # change set earlier is flushed by it, outside the `try` below, and a device another
    # request deleted then raises StaleDataError here instead of the unknown device's
    # answer.
    if "field_data" in update_data and update_data["field_data"] is not None:
        result = await db.execute(
            select(DeviceTemplate).where(DeviceTemplate.id == device.template_id)
        )
        template = result.scalar_one_or_none()
        if template:
            validate_field_data(template, update_data["field_data"], stored=device.field_data)

    if modified_by is not None:
        device.modified_by = modified_by
        device.modified_by_name = modified_by_name
    device_name = update_data.get("name", device.name)
    for field, value in update_data.items():
        setattr(device, field, value)
    # The device can be deleted by another request after the read above: the UPDATE
    # then changes no row, or the read-back finds none, and the answer is the
    # unknown device's (issue #1829).
    try:
        await db.commit()
    except StaleDataError:
        await db.rollback()
        return None
    except IntegrityError as exc:
        await db.rollback()
        # Only a unique violation is a name clash. Anything else keeps a generic
        # 409 so it is never mislabeled as a duplicate name (issue #1016).
        raise _device_write_refused(exc, device_name) from exc
    return await read_committed(db, Device, device_id)


async def delete_device(db: AsyncSession, device_id: uuid.UUID) -> bool:
    device = await get_device(db, device_id)
    if not device:
        return False
    await db.delete(device)
    try:
        await db.commit()
    except IntegrityError as exc:
        # A hypervisor that named the device as its switch after the route asked
        # (INV-HYP-20); any other refusal propagates.
        await db.rollback()
        if sqlstate_of(exc) == FOREIGN_KEY_VIOLATION:
            await refuse_delete_of_a_switch(db, device_id)
        raise
    return True


# Upper bound on the name-disambiguation loop for generated dynamic-instance
# names. A count this high never happens in practice (one reservation would need
# this many instances of one template); the cap just guarantees termination if
# name generation ever fought a pathological set of pre-existing collisions.
_MAX_NAME_ATTEMPTS = 10_000


def generated_device_name(template_name: str, reservation_id: uuid.UUID, n: int) -> str:
    """The name of the n-th generated dynamic-instance device of a reservation:
    "<template name>-<first 8 characters of reservation_id>-<n>", always within the
    devices.name column (DEVICE_NAME_MAX_LENGTH characters).

    A template name is itself up to DEVICE_NAME_MAX_LENGTH characters, so the
    template part is cut from its end, by characters (what the column counts),
    until the whole name fits; the "-<reservation>-<n>" suffix is never cut. The
    name is a function of its three inputs alone, and two names with a different n
    differ in their suffix. Names of two templates that agree on their first
    characters may agree on the cut part; the database's unique name then refuses
    the second, and the caller tries the next n, as for any taken name.
    """
    suffix = f"-{str(reservation_id)[:8]}-{n}"
    return template_name[: DEVICE_NAME_MAX_LENGTH - len(suffix)] + suffix


async def _get_device_by_request_id(db: AsyncSession, request_id: uuid.UUID) -> Device | None:
    result = await db.execute(select(Device).where(Device.request_id == request_id))
    return result.unique().scalar_one_or_none()


class _Instance(NamedTuple):
    """What a dynamic instance is stored from, read and validated in the transaction that
    stores it: its template, its field_data, and its ports as (name, port template,
    field_data)."""

    template: DeviceTemplate
    field_data: dict[str, Any]
    ports: list[tuple[str, uuid.UUID, dict[str, Any]]]


async def _insert_dynamic_device(
    db: AsyncSession, name: str, instance: _Instance, request_id: uuid.UUID | None = None
) -> Device | None:
    """Store one RESERVED dynamic-instance device with its ports through
    ``_store_new_device``, or answer None when the name or the request_id is taken, so the
    caller can look for a device holding the request_id and otherwise treat the name as
    taken (issue #275)."""
    return await _store_new_device(
        db,
        Device(
            name=name,
            template_id=instance.template.id,
            topology_type=TopologyType.CLOUD,
            status=DeviceStatus.RESERVED,
            field_data=instance.field_data,
            request_id=request_id,
            ports_reported=bool(instance.ports),
            ports=[
                Port(name=port_name, template_id=port_template_id, field_data=dict(field_data))
                for port_name, port_template_id, field_data in instance.ports
            ],
        ),
    )


async def _holder_of_request_id(db: AsyncSession, request_id: uuid.UUID | None) -> Device | None:
    """After a unique violation: the device that already holds this request_id, if
    the violation was a concurrent create with it; None when there is no request_id
    or no such device, so the violation was the name."""
    if request_id is None:
        return None
    return await _get_device_by_request_id(db, request_id)


async def _read_instance(
    db: AsyncSession,
    template_id: uuid.UUID,
    given: dict[str, Any] | None,
    port_names: Sequence[str],
) -> _Instance:
    """The dynamic template, read `FOR SHARE`, a copy of `given` validated against it with
    the template's defaults filled in, and one port for each of `port_names`.

    The ports are made from the template's port template (`port_template_for`), with that
    one's defaults. A field it requires and has no default for is left out, and is no
    refusal: the recipe reports a card's name alone, and by now the machine exists. An
    admin may fill it in as on any port.

    The shared lock is held until the instance's insert commits or rolls back, so a
    dynamic template update that sends sections (INV-TPL-31) or names `driver_id` or
    `hypervisor_id` (INV-TPL-33), which reads the row `FOR UPDATE` before it counts
    the template's instances (`template_service._lock_template_row`), waits for this
    create and then counts its row, and a create that starts while such an update is
    open waits for it and validates against the updated sections. SQLite has no row
    locks and ignores the clause.
    """
    result = await db.execute(
        select(DeviceTemplate)
        .where(DeviceTemplate.id == template_id)
        .with_for_update(read=True, of=DeviceTemplate)
    )
    template = result.scalar_one_or_none()
    if not template:
        raise HTTPException(status_code=422, detail="Template not found")
    if template.template_type != "dynamic":
        raise HTTPException(status_code=422, detail="Template is not a dynamic template")
    field_data = dict(given or {})
    validate_field_data(template, field_data, allow_unknown=True)
    if not port_names:
        return _Instance(template, field_data, [])
    port_template = await port_template_for(db, template)
    port_data: dict[str, Any] = {}
    _fill_defaults(_defined_fields(port_template), port_data)
    return _Instance(
        template, field_data, [(name, port_template.id, port_data) for name in port_names]
    )


async def create_dynamic_instance_device(
    db: AsyncSession,
    template_id: uuid.UUID,
    reservation_id: uuid.UUID,
    name: str | None = None,
    field_data: dict[str, Any] | None = None,
    request_id: uuid.UUID | None = None,
    port_names: Sequence[str] = (),
) -> Device:
    """Materialize a dynamic template as a RESERVED device (internal path only), with a port
    for each of `port_names`, the network cards its recipe reported (INV-DYN-13).

    Accepts only dynamic templates. When name is omitted the server generates
    "<template-name>-<first 8 chars of reservation_id>-<n>", disambiguating n on
    collision, with the template part shortened so the name fits its column
    (generated_device_name). field_data is validated against the template but tolerates unknown
    keys, since the recipe's create_instance result carries instance attributes
    that are not template fields.

    Idempotent on request_id (issue #275): a redelivered create carrying a
    request_id that already materialized a device returns that existing row
    instead of erroring, so the execution consumer converges on one device row
    across a NATS redelivery. The endpoint returns 201 in both the fresh and the
    return-existing cases: the response body is the same device shape either way,
    so the consumer needs no branching on a 200-vs-201 distinction. A device that exists
    is answered as it is: no port is added to it.
    """
    instance = await _read_instance(db, template_id, field_data, port_names)

    # Fast path: a redelivery whose request_id already has a device converges on
    # it without re-inserting. The insert paths below look again after a unique
    # violation, to cover a concurrent create that raced this one.
    if request_id is not None:
        existing = await _get_device_by_request_id(db, request_id)
        if existing is not None:
            return existing

    if name is not None:
        device = await _insert_dynamic_device(db, name, instance, request_id)
        if device is None:
            existing = await _holder_of_request_id(db, request_id)
            if existing is not None:
                return existing
            raise HTTPException(status_code=409, detail=device_name_taken_detail(name))
    else:
        # Read once, before the loop: a refused insert rolls back, which expires the
        # template row. The prefix is named in the exhaustion detail only; each tried
        # name is generated_device_name's.
        template_name = instance.template.name
        prefix = f"{template_name}-{str(reservation_id)[:8]}"
        device: Device | None = None
        n = 1
        while device is None and n <= _MAX_NAME_ATTEMPTS:
            device = await _insert_dynamic_device(
                db,
                generated_device_name(template_name, reservation_id, n),
                instance,
                request_id,
            )
            if device is None:
                # A concurrent create with this request_id won the race: converge on
                # its row rather than burning name attempts that all collide.
                # Otherwise the name is taken; try the next n.
                existing = await _holder_of_request_id(db, request_id)
                if existing is not None:
                    return existing
                n += 1
                # The refused insert rolled back, which let go of the template row:
                # read it again FOR SHARE and validate against what it holds now.
                instance = await _read_instance(db, template_id, field_data, port_names)
        if device is None:
            raise HTTPException(
                status_code=409,
                detail=f"Could not generate a unique device name for prefix '{prefix}'",
            )

    return device


async def delete_dynamic_instance_device(db: AsyncSession, device_id: uuid.UUID) -> str:
    """Delete a dynamic-instance device (internal path only).

    Returns "deleted" on success, "not_found" if absent, "not_dynamic" if the
    device's template is not dynamic (this surface only manages dynamic
    instances). The caller maps these to 204/404/409.
    """
    device = await get_device(db, device_id)
    if not device:
        return "not_found"
    if device.template is None or device.template.template_type != "dynamic":
        return "not_dynamic"
    await db.delete(device)
    await db.commit()
    return "deleted"


async def set_device_status(
    db: AsyncSession, device_id: uuid.UUID, status: DeviceStatus
) -> Device | None:
    device = await get_device(db, device_id)
    if not device:
        return None
    device.status = status
    # The device can be deleted by another request after the read above: the UPDATE
    # then changes no row, or the read-back finds none, and the answer is the
    # unknown device's (issue #1829).
    try:
        await db.commit()
    except StaleDataError:
        await db.rollback()
        return None
    return await read_committed(db, Device, device_id)


class StatusBatchResult(NamedTuple):
    """What `set_device_statuses` did. When `missing`, the ids no device row has in request
    order, is not empty, nothing was written and the rest is empty. `at_status` are the ids
    now at the status asked for. `newer_number` is the newest number a listed device had
    that is above the write's own, None when there is none."""

    missing: list[uuid.UUID]
    at_status: list[uuid.UUID]
    newer_number: int | None


async def set_device_statuses(
    db: AsyncSession,
    device_ids: list[uuid.UUID],
    status: DeviceStatus,
    only_from: DeviceStatus | None = None,
    write_number: int | None = None,
) -> StatusBatchResult:
    """Set every device in `device_ids` to `status` in one transaction, all or nothing
    (issue #1351, INV-STATUS-10). With `only_from`, a device at any other status keeps it,
    judged under the row lock, so no other write comes between (INV-STATUS-14).

    With `write_number`, a device whose `status_write_number` is above it is left as it is:
    a newer write came first, and this one is late (issue #2533, INV-STATUS-15). Every other
    device takes the number, one whose status does not change too, so that no older write
    changes it after this one was answered.

    One SELECT of the listed rows FOR UPDATE, in id order, whatever the batch size, so a
    concurrent delete or status write of one of them waits for this transaction and two
    overlapping batches lock their common rows in the same order; then one UPDATE of the
    rows whose status differs, and one of those that take the number alone. `updated_at`
    changes with the status only. An error in any statement or in the commit leaves the
    transaction uncommitted, and closing the session rolls it back, so no row is changed.
    """
    rows = (
        await db.execute(
            select(Device.id, Device.status, Device.status_write_number)
            .where(Device.id.in_(device_ids))
            .order_by(Device.id)
            .with_for_update()
        )
    ).all()
    found = {row.id for row in rows}
    missing = [d for d in device_ids if d not in found]
    if missing:
        await db.rollback()
        return StatusBatchResult(missing, [], None)
    late = [row for row in rows if write_number and row.status_write_number > write_number]
    taking = [row for row in rows if row not in late]
    changing = [r.id for r in taking if r.status != status and only_from in (None, r.status)]
    await _write_statuses(db, changing, status, write_number)
    if write_number:
        rest = [row.id for row in taking if row.id not in changing]
        await _write_number_alone(db, rest, write_number)
    await db.commit()
    return StatusBatchResult(
        [],
        [row.id for row in rows if row.id in changing or row.status == status],
        max((row.status_write_number for row in late), default=None),
    )


async def _write_statuses(
    db: AsyncSession, device_ids: list[uuid.UUID], status: DeviceStatus, number: int | None
) -> None:
    if device_ids:
        numbered = {"status_write_number": number} if number else {}
        await db.execute(
            update(Device)
            .where(Device.id.in_(device_ids))
            .values(status=status, **numbered)
            .execution_options(synchronize_session=False)
        )


async def _write_number_alone(db: AsyncSession, device_ids: list[uuid.UUID], number: int) -> None:
    """`updated_at` stays as it was: nothing a reader sees of the device has changed."""
    if device_ids:
        await db.execute(
            update(Device)
            .where(Device.id.in_(device_ids))
            .values(status_write_number=number, updated_at=Device.updated_at)
            .execution_options(synchronize_session=False)
        )
