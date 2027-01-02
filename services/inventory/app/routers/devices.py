import logging
import os
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from herd_common.column_text import ColumnText
from herd_common.internal_auth import internal_token_matches
from herd_common.json_depth import answer_stored_object
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.dependencies.auth import get_current_user_payload, require_admin
from app.models.device import Device, DeviceStatus, TopologyType
from app.models.template import DeviceTemplate
from app.schemas.device import (
    DeviceCreate,
    DeviceResponse,
    DeviceUpdate,
    InstanceRequestClosedResponse,
    InternalDeviceCreate,
    PaginatedDeviceResponse,
)
from app.services.device_delete_guard import assert_device_deletable
from app.services.device_visibility import _resolve_visible_device_ids
from app.services.field_redaction import redact_row_field_data
from app.services.instance_request import close_and_find_device
from app.services.inventory_service import (
    create_device,
    create_dynamic_instance_device,
    delete_device,
    delete_dynamic_instance_device,
    get_device,
    get_devices_by_ids,
    list_devices,
    resolve_poll_interval,
    resolved_poll_interval,
    set_device_status,
    set_device_statuses,
    update_device,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["devices"])

_FAULT_STATUS_SENTINEL = "__herd_fault_status__"


def _fault_injection_enabled() -> bool:
    return os.environ.get("HERD_FAULT_INJECTION", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


class DeviceStatusUpdate(BaseModel):
    status: DeviceStatus


class ResolveByNameRequest(BaseModel):
    names: list[ColumnText]


class ResolveByNameResponse(BaseModel):
    # name to device id; names with no match are omitted so the caller can
    # report them as unresolved.
    resolved: dict[str, uuid.UUID]


class HealthConfigEntry(BaseModel):
    device_id: uuid.UUID
    resolved_interval_seconds: int


# Cap on ids per batch-fetch request. Matches the list endpoint's max page size
# (limit le=500); the request validator rejects a longer raw list with 422
# before deduplication, so the bound is deterministic for callers.
DEVICE_BATCH_MAX_IDS = 500

# The highest number a status write may carry: the column is a BIGINT.
MAX_WRITE_NUMBER = 2**63 - 1


class DeviceBatchRequest(BaseModel):
    device_ids: list[uuid.UUID] = Field(max_length=DEVICE_BATCH_MAX_IDS)


class DeviceBatchResponse(BaseModel):
    # Devices the caller may see, in no guaranteed order. Requested ids that do
    # not exist or fall outside the caller's visibility are omitted (never a
    # per-batch 403/404), so a batch response leaks no existence information a
    # sequence of single GETs would not.
    items: list[DeviceResponse]


class InternalDeviceBatchRequest(BaseModel):
    """Body for POST /internal/devices/batch (ADR 0014 phase 1, issue #34).

    Shares DEVICE_BATCH_MAX_IDS with the public batch route's cap rather than a
    second constant (R6 review fix on 2ade362c): the two routes serve different
    callers, but the cap itself is not a contract coupling worth duplicating.
    """

    device_ids: list[uuid.UUID] = Field(max_length=DEVICE_BATCH_MAX_IDS)


class DeviceStatusBatchRequest(BaseModel):
    """Body for POST /devices/status/batch (issue #1351).

    The cap is the read batches' DEVICE_BATCH_MAX_IDS (500). The largest set the one
    caller sends is a reservation's device set: at most 200 booked devices
    (reservations' `ReservationCreate.device_ids`) plus one instance device for each
    of at most 50 dynamic requests, so 250; sharing the read cap means the write never
    refuses a set the read batch accepts. A longer raw list answers 422 before
    deduplication, so the bound is deterministic for the caller.
    """

    device_ids: list[uuid.UUID] = Field(min_length=1, max_length=DEVICE_BATCH_MAX_IDS)
    status: DeviceStatus
    # Change only the devices that are at this status, and leave each other one as it is.
    only_from: DeviceStatus | None = None
    # Leave each device a write with a higher number has come to first as it is.
    write_number: int | None = Field(default=None, ge=1, le=MAX_WRITE_NUMBER)


class DeviceStatusBatchResponse(BaseModel):
    """The distinct ids now at `status`, sorted. A listed device that is not among them was
    left as it is: with `only_from` in the request it was at neither status, and with
    `write_number` a write with a higher number may have come first. `write_number` is the
    request's, null without one, by which a caller tells an inventory that judges it from one
    that predates it. `newer_number` is the highest number above it that a listed device had,
    null when none had one."""

    status: DeviceStatus
    device_ids: list[uuid.UUID]
    write_number: int | None
    newer_number: int | None


class InternalDeviceBatchEntry(BaseModel):
    """One device's identity and type, for a service-to-service caller that needs
    no field_data, driver, or template detail (ADR 0014 phase 1's cabling L3
    validation pass is the first consumer: it only needs connection_type).

    `resolved_poll_interval_seconds` is the health poller's (issue #2216): the value the
    registry route (`GET /devices/health-config`) gives for the device, null for a device
    that route leaves out. It is always in the answer, so a caller can tell null from an
    inventory that predates the field."""

    id: uuid.UUID
    name: str
    connection_type: str | None = None
    status: DeviceStatus
    exclusive: bool
    resolved_poll_interval_seconds: int | None


def _device_to_response(device: Device, *, redact_passwords: bool = False) -> DeviceResponse:
    # A stored field_data nested deeper than JSON_OBJECT_MAX_DEPTH levels is answered
    # without the top-level keys that make it so, with field_data_withheld true
    # (INV-DEV-19, issue #1842). Every request bounds field_data at that depth
    # (INV-COL-7), so only a row stored before the bound can be deeper, and past 255
    # levels no response could serialize it: every read answering the row would be a
    # 500. Each answer that withholds keys logs one warning naming the device by id,
    # never a key or the content; the stored value is not changed. A non-admin read
    # answers no value at all, with the same flag, when the template does not name its
    # fields (INV-RED-6).
    field_data, withheld = answer_stored_object(
        device.field_data,
        logger=logger,
        row=f"Device {device.id} has a stored field_data",
        extra={"action": "device_field_data_withheld", "device_id": str(device.id)},
    )
    if redact_passwords:
        field_data, unnamed = redact_row_field_data(device.template, field_data)
        withheld = withheld or unnamed
    return DeviceResponse(
        id=device.id,
        name=device.name,
        template_id=device.template_id,
        template_name=device.template.name if device.template else None,
        template_icon=device.template.icon if device.template else None,
        template_vendor=device.template.vendor if device.template else None,
        template_model=device.template.model if device.template else None,
        template_part_number=device.template.part_number if device.template else None,
        topology_type=device.topology_type,
        status=device.status,
        field_data=field_data,
        field_data_withheld=withheld,
        driver_id=device.template.driver_id if device.template else None,
        driver_name=(
            device.template.driver.name if device.template and device.template.driver else None
        ),
        driver_sha256=(
            device.template.driver.sha256 if device.template and device.template.driver else None
        ),
        driver_filename=(
            device.template.driver.filename if device.template and device.template.driver else None
        ),
        connection_type=(
            device.template.driver.connection_type
            if device.template and device.template.driver
            else None
        ),
        exclusive=device.template.exclusive if device.template else True,
        created_at=device.created_at,
        updated_at=device.updated_at,
        created_by=device.created_by,
        created_by_name=device.created_by_name,
        modified_by=device.modified_by,
        modified_by_name=device.modified_by_name,
        poll_interval_seconds=device.poll_interval_seconds,
        resolved_poll_interval_seconds=resolved_poll_interval(device),
        request_id=device.request_id,
    )


@router.get("/devices", response_model=PaginatedDeviceResponse)
async def get_devices(
    template_id: uuid.UUID | None = Query(None),
    topology_type: TopologyType | None = Query(None),
    status: DeviceStatus | None = Query(None),
    dut_only: bool = Query(False),
    search: ColumnText | None = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    """List devices. Non-admin users only see DUTs visible through group assignments."""
    role = payload.get("role", "user")
    visible_ids = None
    is_admin = role in ("admin", "superadmin")
    if not is_admin:
        dut_only = True
        # Fail closed: a malformed token subject is an auth error, not a reason
        # to fall through to showing every device. _resolve_visible_device_ids
        # likewise propagates a 503 on an auth-service outage.
        try:
            user_id = uuid.UUID(payload["sub"])
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=401, detail="invalid token subject") from exc
        visible_ids = await _resolve_visible_device_ids(db, user_id, authorization)

    devices, total = await list_devices(
        db,
        template_id,
        topology_type,
        status,
        skip,
        limit,
        visible_device_ids=visible_ids,
        dut_only=dut_only,
        search=search,
    )

    if is_admin:
        items = [_device_to_response(d) for d in devices]
    else:
        # Mask the values a non-admin read never shows (field_redaction). The
        # template is eager-loaded on Device (lazy="joined"), so this reads
        # already-loaded data and adds no per-device query.
        items = [_device_to_response(d, redact_passwords=True) for d in devices]

    return PaginatedDeviceResponse(
        items=items,
        total=total,
        skip=skip,
        limit=limit,
    )


@router.post("/devices", response_model=DeviceResponse, status_code=status.HTTP_201_CREATED)
async def create_new_device(
    body: DeviceCreate,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(require_admin),
):
    """Add a device to the inventory. Admin or superadmin only."""
    user_id = uuid.UUID(payload["sub"])
    username = payload.get("username", "")
    device = await create_device(db, body, created_by=user_id, created_by_name=username)
    logger.info(
        "Device created: %s",
        device.name,
        extra={"action": "device_create", "device_id": str(device.id)},
    )
    return _device_to_response(device)


@router.post(
    "/devices/internal", response_model=DeviceResponse, status_code=status.HTTP_201_CREATED
)
async def create_dynamic_device_internal(
    body: InternalDeviceCreate,
    db: AsyncSession = Depends(get_db),
    x_internal_token: str = Header(...),
):
    """Materialize a dynamic-template instance as a device. Internal token only.

    Accepts only dynamic templates (422 otherwise). Used by the execution service
    after a recipe's create_instance succeeds; the created device is RESERVED and
    joined to the No Pool group like every device.

    Idempotent on body.request_id (issue #275): a redelivered create carrying a
    request_id that already materialized a device returns that same device with
    201, so a NATS redelivery converges on one device row instead of orphaning a
    duplicate. Omitting request_id preserves the prior always-create behavior.

    410 for a request_id that is closed and has no device (INV-DYN-16): its instance was
    torn down, so nothing may be stored for it any more.
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    device = await create_dynamic_instance_device(
        db,
        template_id=body.template_id,
        reservation_id=body.reservation_id,
        name=body.name,
        field_data=body.field_data,
        request_id=body.request_id,
    )
    logger.info(
        "Dynamic device created: %s",
        device.name,
        extra={"action": "device_create_internal", "device_id": str(device.id)},
    )
    return _device_to_response(device)


@router.post(
    "/devices/internal/requests/{request_id}/close",
    response_model=InstanceRequestClosedResponse,
)
async def close_instance_request_internal(
    request_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    x_internal_token: str = Header(...),
):
    """Say that a dynamic request gets no device any more, and answer the one it has.
    Internal token only (INV-DYN-16, issue #2674).

    Execution's teardown asks this for an instance whose device its ledger does not name:
    its create may have stopped after the device was stored and before it was told, or may
    still be under way. A create that holds the request is waited for, and one that comes
    later is refused, so the answer stays true. Deletes nothing, and may be asked again.
    A request with no device is a 200 with `device_id` null, never a 404: a 404 comes from
    a server without this route and says nothing about the device.
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    device_id = await close_and_find_device(db, request_id)
    logger.info(
        "Dynamic request closed: %s",
        request_id,
        extra={
            "action": "instance_request_closed",
            "request_id": str(request_id),
            "device_id": str(device_id) if device_id else None,
        },
    )
    return InstanceRequestClosedResponse(request_id=request_id, device_id=device_id)


@router.get("/devices/health-config", response_model=list[HealthConfigEntry])
async def list_devices_health_config(
    db: AsyncSession = Depends(get_db),
    x_internal_token: str = Header(...),
):
    """Resolved poll-interval per device for the health-polling scheduler.

    Returns one row per device that has a resolved poll interval
    (`resolve_poll_interval`: its own, else its template's). The scheduler in the
    execution service refreshes this list periodically. Internal token only.
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    query = (
        select(Device.id, Device.poll_interval_seconds, DeviceTemplate.poll_interval_seconds)
        .join(DeviceTemplate, Device.template_id == DeviceTemplate.id)
        .where(
            or_(
                Device.poll_interval_seconds.is_not(None),
                DeviceTemplate.poll_interval_seconds.is_not(None),
            )
        )
    )
    return [
        HealthConfigEntry(device_id=device_id, resolved_interval_seconds=interval)
        for device_id, own, inherited in (await db.execute(query)).all()
        if (interval := resolve_poll_interval(own, inherited)) is not None
    ]


@router.post("/devices/resolve-by-name", response_model=ResolveByNameResponse)
async def resolve_devices_by_name(
    body: ResolveByNameRequest,
    db: AsyncSession = Depends(get_db),
    x_internal_token: str = Header(...),
):
    """Resolve device names to this instance's device ids. Internal token only.

    Used by the cabling service's topology import to rewrite cross-instance
    device references (which travel as names, since UUIDs do not match across
    instances) to local device ids. Names with no match are omitted from the
    response so the caller can reject the referencing rows.
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    names = list({n for n in body.names if n})
    if not names:
        return ResolveByNameResponse(resolved={})
    rows = (await db.execute(select(Device).where(Device.name.in_(names)))).unique().scalars().all()
    return ResolveByNameResponse(resolved={d.name: d.id for d in rows})


@router.post("/devices/batch", response_model=DeviceBatchResponse)
async def get_devices_batch(
    body: DeviceBatchRequest,
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    """Fetch many devices by id in one round-trip (issue #250).

    Replaces the frontend's per-device GET fan-out when hydrating a topology
    canvas. Ids are deduplicated; requested ids that do not exist, or that a
    non-admin cannot see through their group assignments, are OMITTED from the
    response rather than failing the whole batch, mirroring how the per-id GET
    route's 404 was treated by callers. Non-admin visibility uses the same
    group-resolved id set as GET /devices and GET /devices/{id} (fail-closed:
    401 on a malformed token subject, 503 propagated on an auth-service
    outage), and password-typed field values are redacted exactly as on those
    routes. Unlike the list route, no dut_only filter is forced: this endpoint
    resolves explicit ids (like the single GET it replaces), so a granted
    infrastructure switch on a canvas still hydrates for a non-admin.
    """
    ids = list(dict.fromkeys(body.device_ids))
    if not ids:
        return DeviceBatchResponse(items=[])

    role = payload.get("role", "user")
    is_admin = role in ("admin", "superadmin")
    if not is_admin:
        # Fail closed: a malformed token subject is an auth error, not a reason
        # to fall through to fetching every requested device.
        try:
            user_id = uuid.UUID(payload["sub"])
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=401, detail="invalid token subject") from exc
        visible_ids = await _resolve_visible_device_ids(db, user_id, authorization)
        ids = [i for i in ids if i in visible_ids]
        if not ids:
            return DeviceBatchResponse(items=[])

    devices = await get_devices_by_ids(db, ids)

    if is_admin:
        return DeviceBatchResponse(items=[_device_to_response(d) for d in devices])
    # Mask the values a non-admin read never shows, as on the list route (the
    # template is eager-loaded, so this adds no queries).
    return DeviceBatchResponse(
        items=[_device_to_response(d, redact_passwords=True) for d in devices]
    )


@router.get("/devices/{device_id}", response_model=DeviceResponse)
async def get_device_by_id(
    device_id: uuid.UUID,
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    """Get a single device.

    Non-admins only see devices visible through their group assignments,
    matching the list endpoint; a device outside that set returns 404 (no
    existence leak) rather than exposing its metadata and field_data.
    """
    device = await get_device(db, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    role = payload.get("role", "user")
    if role not in ("admin", "superadmin"):
        try:
            user_id = uuid.UUID(payload["sub"])
        except (KeyError, ValueError):
            raise HTTPException(status_code=404, detail="Device not found") from None
        visible_ids = await _resolve_visible_device_ids(db, user_id, authorization)
        if device.id not in visible_ids:
            raise HTTPException(status_code=404, detail="Device not found")
        # Non-admins may see the device but not its secrets: mask the values
        # field_redaction treats as password-typed, keeping the keys so the
        # response shape is stable.
        return _device_to_response(device, redact_passwords=True)
    return _device_to_response(device)


@router.post("/internal/devices/batch", response_model=list[InternalDeviceBatchEntry])
async def get_devices_batch_internal(
    body: InternalDeviceBatchRequest,
    db: AsyncSession = Depends(get_db),
    x_internal_token: str = Header(...),
):
    """Fetch many devices' identity and type in one round-trip. Internal
    service-to-service endpoint, guarded by token (ADR 0014 phase 1, issue #34).

    Feeds cabling's L3 routing-intent validation pass, which needs each
    L3-carrying switch node's connection_type and has no acting user to forward.
    Deliberately thinner than the public `/devices/batch` (no field_data, driver,
    or template detail): identity, type, and the resolved poll interval, by which
    execution's health poller learns that a device its registry lacks has one (issue
    #2216). Ids that do not exist are
    OMITTED from the response, mirroring the public batch route's convention;
    requesting no ids returns an empty list with no query.
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    ids = list(dict.fromkeys(body.device_ids))
    if not ids:
        return []
    devices = await get_devices_by_ids(db, ids)
    return [
        InternalDeviceBatchEntry(
            id=d.id,
            name=d.name,
            connection_type=(
                d.template.driver.connection_type if d.template and d.template.driver else None
            ),
            status=d.status,
            exclusive=d.template.exclusive if d.template else True,
            resolved_poll_interval_seconds=resolved_poll_interval(d),
        )
        for d in devices
    ]


@router.get("/devices/{device_id}/internal", response_model=DeviceResponse)
async def get_device_by_id_internal(
    device_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    x_internal_token: str = Header(...),
):
    """Get a single device. Internal service-to-service endpoint, guarded by token."""
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    device = await get_device(db, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    return _device_to_response(device)


@router.put("/devices/{device_id}", response_model=DeviceResponse)
async def update_device_by_id(
    device_id: uuid.UUID,
    body: DeviceUpdate,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(require_admin),
):
    """Update a device. Admin or superadmin only."""
    user_id = uuid.UUID(payload["sub"])
    username = payload.get("username", "")
    device = await update_device(
        db, device_id, body, modified_by=user_id, modified_by_name=username
    )
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    logger.info(
        "Device updated: %s",
        device_id,
        extra={"action": "device_update", "device_id": str(device_id)},
    )
    return _device_to_response(device)


@router.delete("/devices/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_device_by_id(
    device_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    """Remove a device from the inventory. Admin or superadmin only.

    Issue #391: an unconditional delete orphans the device UUID in
    reservations, cabling, and execution (no cross-schema FKs by design), so
    it is refused while a live reservation depends on the device. Issue #900:
    "depends on" includes a device that is only a transit hop on a saved fork,
    not just a booked member. One helper, `assert_device_deletable`, asks both
    reservations (members) and cabling (fork hops) and raises the 409
    `device_in_use` (with `reservation_ids`, `transit_reservation_ids`, and the
    names of the latter, `transit_reservations`) or a
    fail-closed 503. Issue #940: after that, a device any cabling connection
    still names is refused with 409 `device_cabled` (`connection_count`,
    `connection_ids`); remove the cables first; see
    app/services/device_delete_guard.py for the exact shapes and the known
    post-cancel teardown window. Unlike the restore guard
    there is no caller-owned exemption, and no force flag.
    """
    device = await get_device(db, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    await assert_device_deletable(device_id)

    deleted = await delete_device(db, device_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Device not found")
    logger.info(
        "Device deleted: %s",
        device_id,
        extra={"action": "device_delete", "device_id": str(device_id)},
    )


@router.delete("/devices/{device_id}/internal", status_code=status.HTTP_204_NO_CONTENT)
async def delete_dynamic_device_internal(
    device_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    x_internal_token: str = Header(...),
):
    """Delete a dynamic-instance device. Internal token only.

    404 if the device is absent; 409 if it is not a dynamic instance, since this
    surface only manages dynamic instances (physical devices are admin-managed).

    Deliberately runs no find_blocking_reservations_for_device check, unlike the
    admin DELETE above: execution calls this only from its own dynamic-teardown
    flow (a reservation's terminal transition, or a device removed from a still
    non-terminal one via PATCH), and in both cases the owning reservation is
    itself the caller driving this delete, so it would always show up as the
    blocker; the admin route's guard would be circular here rather than
    protective.
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    outcome = await delete_dynamic_instance_device(db, device_id)
    if outcome == "not_found":
        raise HTTPException(status_code=404, detail="Device not found")
    if outcome == "not_dynamic":
        raise HTTPException(status_code=409, detail="Device is not a dynamic instance")
    logger.info(
        "Dynamic device deleted: %s",
        device_id,
        extra={"action": "device_delete_internal", "device_id": str(device_id)},
    )


@router.post("/devices/{device_id}/status", response_model=DeviceResponse)
async def update_device_status_internal(
    device_id: uuid.UUID,
    body: DeviceStatusUpdate,
    db: AsyncSession = Depends(get_db),
    x_internal_token: str = Header(...),
):
    """Update one device's status. Internal service-to-service endpoint, guarded by token.

    No HERD service of this release calls it: reservations writes every hold through
    `POST /devices/status/batch` (issue #1351). It is kept for one release so a
    reservations of the previous release keeps working against this inventory while
    an upgrade recreates the two services one after the other, and is to be removed in
    the release after this one (INV-STATUS-5).
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    # Test-only fault-injection seam (issue #214). Double-gated: active only when
    # HERD_FAULT_INJECTION is set (dev/test compose override; never in `make prod`)
    # AND the target device's name carries the sentinel. Lets integration tests
    # drive the provisioning FAILED + device-revert path by failing one device's
    # status update on demand. Inert in production (env unset) and for normal devices.
    if _fault_injection_enabled():
        existing = await get_device(db, device_id)
        if existing is not None and _FAULT_STATUS_SENTINEL in (existing.name or ""):
            raise HTTPException(
                status_code=503,
                detail="fault injection: simulated inventory status-update failure",
            )
    device = await set_device_status(db, device_id, body.status)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    return _device_to_response(device)


@router.post("/devices/status/batch", response_model=DeviceStatusBatchResponse)
async def update_device_statuses_batch_internal(
    body: DeviceStatusBatchRequest,
    db: AsyncSession = Depends(get_db),
    x_internal_token: str = Header(...),
):
    """Set many devices' status in one transaction, all or nothing (issue #1351).
    Internal service-to-service endpoint, guarded by token like the per-device route
    (INV-INT-1).

    Reservations writes every device hold with it, one call per transition. Ids are
    deduplicated. If any listed id has no device, nothing is written and the answer
    is 404 with `{"error": "devices_not_found", "device_ids": [...]}` naming every
    such id, so a caller releasing devices can drop them and send the rest. The same
    status sent again changes nothing, so a retry after an unknown outcome is safe.

    With `only_from`, only the listed devices at that status are changed, so a status
    somebody else has set stands, whenever they set it. One left as it is refuses nothing.

    With `write_number`, a write that arrives after one with a higher number changes nothing
    on the devices that one listed (INV-STATUS-15): its sender may have stopped waiting for
    it long ago, and what it says of them is out of date.
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    ids = list(dict.fromkeys(body.device_ids))
    # The per-device route's test-only fault seam (issue #214, INV-STATUS-6), for the
    # batch as a whole: a batch holding a sentinel-named device is refused with 503
    # and writes nothing. The name read runs only while HERD_FAULT_INJECTION is on.
    if _fault_injection_enabled():
        names = (await db.execute(select(Device.name).where(Device.id.in_(ids)))).scalars()
        if any(_FAULT_STATUS_SENTINEL in (name or "") for name in names):
            raise HTTPException(
                status_code=503,
                detail="fault injection: simulated inventory status-update failure",
            )
    done = await set_device_statuses(db, ids, body.status, body.only_from, body.write_number)
    if done.missing:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "devices_not_found",
                "device_ids": sorted(str(d) for d in done.missing),
            },
        )
    return DeviceStatusBatchResponse(
        status=body.status,
        device_ids=sorted(done.at_status, key=str),
        write_number=body.write_number,
        newer_number=done.newer_number,
    )
