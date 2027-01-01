import logging
import uuid
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from herd_common.device_config import (
    ConfigValidationError,
    PublishedSchemaError,
    judge_on_a_worker,
    validate_device_config,
    validate_device_config_with_schema,
)
from herd_common.internal_auth import internal_token_matches
from herd_common.reservation_names import name_blocking_reservations
from herd_common.validation_errors import LARGE_JSON_BODY_BYTES, extends_body_limit
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.models.device import Device
from app.models.device_config_version import DeviceConfigVersion
from app.schemas.device_config import (
    DeviceConfigApplyResponse,
    DeviceConfigDiff,
    DeviceConfigRestoreRequest,
    DeviceConfigVersionCreate,
    DeviceConfigVersionDetail,
    DeviceConfigVersionResponse,
    PaginatedDeviceConfigVersions,
)
from app.services.activity_events import stage_config_version_activity
from app.services.apply_outcome import (
    NOT_SENT_ERRORS,
    OUTCOME_NOT_KNOWN_ERROR,
    STORED_CONFIG_TOO_DEEP_DETAIL,
    execute_timeout,
    judge_success_answer,
    move_current_config_pointer,
    record_run_on_version,
    refusal_error,
    stored_config_too_deep,
    unreachable_error,
)
from app.services.config_diff import render_unified_diff
from app.services.db_refusal import read_committed
from app.services.device_visibility import (
    _resolve_visible_device_ids,
    check_device_read_visibility,
)
from app.services.manage_guard import (
    IMMEDIATE_APPLY_FORBIDDEN_DETAIL,
    _assert_driver_can_configure,
    _is_admin,
    _user_can_manage_device,
    _user_has_explicit_manage,
)
from app.services.published_schema import published_schema_for_device
from app.services.reservation_guard import find_blocking_reservations_for_device
from app.services.template_service import _integrity_kind

logger = logging.getLogger(__name__)

router = APIRouter(tags=["device-configs"])


async def _load_device(db: AsyncSession, device_id: uuid.UUID) -> Device:
    device = await db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    return device


def _connection_type_for(device: Device) -> str:
    template = device.template
    driver = template.driver if template else None
    if not driver or not driver.connection_type:
        raise HTTPException(
            status_code=422,
            detail="Device has no driver-defined connection_type; cannot validate config",
        )
    return driver.connection_type


async def _validate_config_for_device(
    device: Device,
    connection_type: str,
    config: dict | None,
) -> None:
    """Validate a device config, preferring the driver-published schema.

    Resolution order (issue #23):
      1. driver-published schema (proxied from execution), if any, else
      2. the hardcoded CONFIG_SCHEMAS registry (today's behavior).

    published_schema_for_device already fails open to None when execution is
    unreachable, so an outage degrades to the registry rather than 503-ing the
    write. A published schema that is itself unsafe or invalid, or one the schema
    library cannot judge the config with (a cyclic $ref, issue #1923), raises
    PublishedSchemaError from the validator; we log its fixed text and fall back to the
    registry too, never breaking the write. Raises ConfigValidationError (mapped
    to 422 by the caller) on a genuine validation failure, and for a config the
    registry's schema cannot judge within a judgment's bounds (CFG-SCHEMA-17). Each
    judgment runs on a worker thread (`judge_on_a_worker`).
    """
    published = await published_schema_for_device(device)
    if published is not None:
        try:
            await judge_on_a_worker(
                validate_device_config_with_schema,
                connection_type,
                config,
                schema=published,
                role=device.name,
            )
            return
        except PublishedSchemaError as exc:
            logger.warning(
                "Driver-published schema for device %s is unusable (%s); "
                "falling back to the registry",
                device.name,
                exc,
            )
    await judge_on_a_worker(validate_device_config, connection_type, config, role=device.name)


async def _load_version(
    db: AsyncSession, device_id: uuid.UUID, version_id: uuid.UUID
) -> DeviceConfigVersion:
    version = await db.get(DeviceConfigVersion, version_id)
    if not version or version.device_id != device_id:
        raise HTTPException(status_code=404, detail="Config version not found")
    return version


def _refuse_too_deep_config(version: DeviceConfigVersion) -> None:
    """Raise 409 `STORED_CONFIG_TOO_DEEP_DETAIL` for a version whose stored config
    nests deeper than the request bound (`stored_config_too_deep`, which logs one
    warning naming the version and the device by id, never the content): every route
    that answers, compares, copies, or applies the config body calls this (CFG-VER-3,
    issues #1842 and #1857)."""
    if stored_config_too_deep(version):
        raise HTTPException(status_code=409, detail=STORED_CONFIG_TOO_DEEP_DETAIL)


@router.get(
    "/devices/{device_id}/config-versions",
    response_model=PaginatedDeviceConfigVersions,
)
async def list_config_versions(
    device_id: uuid.UUID,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    payload: dict = Depends(get_current_user_payload),
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
):
    device = await _load_device(db, device_id)
    await check_device_read_visibility(db, device_id, payload, authorization)

    count = (
        await db.execute(
            select(func.count())
            .select_from(DeviceConfigVersion)
            .where(DeviceConfigVersion.device_id == device_id)
        )
    ).scalar() or 0

    rows = (
        (
            await db.execute(
                select(DeviceConfigVersion)
                .where(DeviceConfigVersion.device_id == device_id)
                .order_by(DeviceConfigVersion.version_number.desc())
                .offset(skip)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )

    return PaginatedDeviceConfigVersions(
        items=[DeviceConfigVersionResponse.model_validate(r) for r in rows],
        total=count,
        skip=skip,
        limit=limit,
        # Issue #2070 (CFG-VER-17): what the device runs, from the device row read
        # above; answered only past the visibility check, so a caller who may not see
        # the device gets its 404 and no pointer.
        current_config_version_id=device.current_config_version_id,
    )


@router.get(
    "/devices/{device_id}/config-versions/diff",
    response_model=DeviceConfigDiff,
)
async def diff_config_versions(
    device_id: uuid.UUID,
    a: uuid.UUID = Query(..., alias="from"),
    b: uuid.UUID = Query(..., alias="to"),
    payload: dict = Depends(get_current_user_payload),
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
):
    await _load_device(db, device_id)
    await check_device_read_visibility(db, device_id, payload, authorization)
    va = await _load_version(db, device_id, a)
    vb = await _load_version(db, device_id, b)
    # After both 404s, `from` before `to`: a stored config nested past the request
    # bound is refused with the fixed 409 (CFG-VER-3, issue #1857), never rendered.
    _refuse_too_deep_config(va)
    _refuse_too_deep_config(vb)
    diff = render_unified_diff(
        va.config,
        vb.config,
        label_a=f"v{va.version_number}",
        label_b=f"v{vb.version_number}",
    )
    return DeviceConfigDiff(version_a=va.id, version_b=vb.id, diff=diff)


@router.get(
    "/devices/{device_id}/config-versions/latest/internal",
    response_model=DeviceConfigVersionDetail,
)
async def get_latest_config_version_internal(
    device_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    x_internal_token: str = Header(...),
):
    """Get a device's latest config version. Internal service-to-service endpoint.

    Serves the execution service's L3 route provisioning (issue #20): the NATS
    consumer has no acting user, so it cannot call the JWT-gated config-version
    endpoints. Latest means highest version_number, deliberately NOT the
    current_config_version_id pointer, which tracks what a configure action
    last applied rather than the newest validated intent.
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    await _load_device(db, device_id)
    version = (
        await db.execute(
            select(DeviceConfigVersion)
            .where(DeviceConfigVersion.device_id == device_id)
            .order_by(DeviceConfigVersion.version_number.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if version is None:
        raise HTTPException(status_code=404, detail="No config versions for device")
    _refuse_too_deep_config(version)
    return DeviceConfigVersionDetail.model_validate(version)


@router.get(
    "/devices/{device_id}/config-versions/{version_id}",
    response_model=DeviceConfigVersionDetail,
)
async def get_config_version(
    device_id: uuid.UUID,
    version_id: uuid.UUID,
    payload: dict = Depends(get_current_user_payload),
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
):
    await _load_device(db, device_id)
    await check_device_read_visibility(db, device_id, payload, authorization)
    version = await _load_version(db, device_id, version_id)
    _refuse_too_deep_config(version)
    return DeviceConfigVersionDetail.model_validate(version)


async def _next_version_number(db: AsyncSession, device_id: uuid.UUID) -> int:
    current = (
        await db.execute(
            select(func.max(DeviceConfigVersion.version_number)).where(
                DeviceConfigVersion.device_id == device_id
            )
        )
    ).scalar()
    return (current or 0) + 1


# Each retry recomputes max+1 against the committed rows, so a small cap absorbs
# realistic contention on one device; exhaustion means something else is wrong.
# Same shape as cabling's version_service._commit_with_new_version.
_MAX_VERSION_ALLOCATE_ATTEMPTS = 5

# Pinned (issue #1095): tests match on this exact string.
VERSION_ALLOCATION_CONFLICT_DETAIL = (
    "Could not allocate a config version number under concurrent writes; retry the request"
)


async def _commit_new_version(
    db: AsyncSession, device_id: uuid.UUID, version: DeviceConfigVersion
) -> None:
    """Number `version` max+1 for its device and commit, retrying on a collision.

    Issue #1095. The read of max+1 and the insert are not atomic, so two concurrent
    writers for one device can pick the same number. The unique index
    ix_device_config_versions_device_version (declared on the model, ensured by
    migration 0023) is the arbiter: the loser's commit raises a unique violation,
    rolls back, recomputes max+1 against the winner's committed row, and tries
    again. Only a unique violation is retried. A foreign-key refusal means the
    device was deleted after the route read it (a version references only its
    device and, on a restore, a version of the same device, which goes with it):
    the answer is the route's unknown-device 404 (issue #1829). Any other
    integrity error propagates. Past the cap the caller gets 409
    VERSION_ALLOCATION_CONFLICT_DETAIL rather than a 500 or a duplicate number.

    Issue #1945 (CFG-VER-16): each attempt stages the version's `device.activity`
    event (`stage_config_version_activity`) before its commit, because the rollback
    after a collision discards the staged row with the version. So the version that
    commits commits with exactly one event, and a refused write, here or in the route
    before this call, leaves none. One clock read per attempt is both the version's
    `created_at` and the event's `occurred_at`. The event is staged BEFORE the version
    is added to the session: on PostgreSQL the staging runs a statement (`pg_notify`),
    whose autoflush would otherwise insert the version there, outside the `try`, and
    a collision would escape as a 500 instead of being retried.
    """
    for attempt in range(_MAX_VERSION_ALLOCATE_ATTEMPTS):
        version.version_number = await _next_version_number(db, device_id)
        version.created_at = datetime.now(timezone.utc)
        await stage_config_version_activity(db, device_id=device_id, occurred_at=version.created_at)
        db.add(version)
        try:
            await db.commit()
            return
        except IntegrityError as exc:
            await db.rollback()
            kind = _integrity_kind(exc)
            if kind == "foreign_key":
                raise HTTPException(status_code=404, detail="Device not found") from exc
            if kind != "unique":
                raise
            logger.info(
                "config version number %s for device %s collided (attempt %d)",
                version.version_number,
                device_id,
                attempt + 1,
                extra={"action": "config_version_number_collision"},
            )
    logger.warning(
        "config version allocation for device %s exhausted %d attempts",
        device_id,
        _MAX_VERSION_ALLOCATE_ATTEMPTS,
        extra={"action": "config_version_allocation_exhausted"},
    )
    raise HTTPException(status_code=409, detail=VERSION_ALLOCATION_CONFLICT_DETAIL)


async def _read_back_version(db: AsyncSession, version_id: uuid.UUID) -> DeviceConfigVersion:
    """The version a create or restore just committed, read back (issue #1829). A
    version goes with its device (ON DELETE CASCADE), so a version that is gone
    means another request deleted the device after the commit: the answer is the
    route's unknown-device 404."""
    stored = await read_committed(db, DeviceConfigVersion, version_id)
    if stored is None:
        raise HTTPException(status_code=404, detail="Device not found")
    return stored


@router.post(
    "/devices/{device_id}/config-versions",
    response_model=DeviceConfigVersionDetail,
    status_code=status.HTTP_201_CREATED,
)
# A device configuration, which may be a whole running configuration: a large
# JSON body (issue #1484).
@extends_body_limit(lambda: LARGE_JSON_BODY_BYTES)
async def create_config_version(
    device_id: uuid.UUID,
    body: DeviceConfigVersionCreate,
    payload: dict = Depends(get_current_user_payload),
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
):
    device = await _load_device(db, device_id)

    # ACL gate: writing a new config version is a write that materially affects
    # how the device gets configured the next time something fires it, so we
    # require `manage` (matching the apply path). Admins bypass.
    if not _is_admin(payload):
        allowed = await _user_can_manage_device(payload["sub"], device_id, authorization)
        if not allowed:
            raise HTTPException(
                status_code=403,
                detail=(
                    "manage permission required on this device (or active reservation ownership)"
                ),
            )

    connection_type = _connection_type_for(device)

    # The rows are read; the session gives its pooled connection back before the config
    # is judged, so a create waiting for its turn holds none (as in
    # `driver_service.download_driver`). The rows' loaded columns stay readable.
    await db.close()
    try:
        await _validate_config_for_device(device, connection_type, body.config)
    except ConfigValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    version = DeviceConfigVersion(
        device_id=device_id,
        connection_type=connection_type,
        config=body.config,
        description=body.description,
        created_by=uuid.UUID(payload["sub"]),
        author_name=payload.get("username", ""),
    )
    # `device.current_config_version_id` is intentionally NOT flipped here.
    # The pointer means "what is actually applied", and a draft creation does
    # not apply anything. `apply_config_version` flips it after a successful
    # run.
    await _commit_new_version(db, device_id, version)
    return DeviceConfigVersionDetail.model_validate(await _read_back_version(db, version.id))


@router.post(
    "/devices/{device_id}/config-versions/{version_id}/restore",
    response_model=DeviceConfigVersionDetail,
    status_code=status.HTTP_201_CREATED,
)
async def restore_config_version(
    device_id: uuid.UUID,
    version_id: uuid.UUID,
    body: DeviceConfigRestoreRequest,
    payload: dict = Depends(get_current_user_payload),
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
):
    device = await _load_device(db, device_id)

    if not _is_admin(payload):
        allowed = await _user_can_manage_device(payload["sub"], device_id, authorization)
        if not allowed:
            raise HTTPException(
                status_code=403,
                detail=(
                    "manage permission required on this device (or active reservation ownership)"
                ),
            )

    source = await _load_version(db, device_id, version_id)
    # Before the reservations check and any write: a restore copies the stored config
    # into a new version, which the request bound would refuse (INV-COL-7).
    _refuse_too_deep_config(source)

    # Issue #337: block a restore that would pull config out from under an
    # active reservation someone else holds, mirroring topology restore's
    # active-reservation lock (services/cabling/app/routes/versions.py). A
    # reservation the caller owns is exempt: `_user_can_manage_device` above
    # already treats owning an active reservation on this device as
    # equivalent to `manage`, so a reservation holder restoring their own
    # device mid-reservation is the self-service case that ACL widening
    # exists for, not the surprise-rollback case this guard targets.
    blocking = await find_blocking_reservations_for_device(device_id)
    blocking_others = [b for b in blocking if str(b.get("user_id") or "") != payload["sub"]]
    if blocking_others:
        # Issue #2153: each one the caller may see carries its purpose and owner. One
        # they may not, as a `manage` grant holder may not see another user's booking
        # of this device, is described by its status only.
        user_id = uuid.UUID(payload["sub"])
        named = await name_blocking_reservations(
            [
                {
                    "id": str(b.get("id")),
                    "status": b.get("status"),
                    "end_time": b.get("end_time"),
                }
                for b in blocking_others
            ],
            base_url=settings.reservations_service_url,
            token=settings.internal_api_token,
            caller_id=user_id,
            is_admin=_is_admin(payload),
            visible_device_ids=lambda: _resolve_visible_device_ids(db, user_id, authorization),
        )
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Device has active reservations; restore blocked",
                "reservations": named,
            },
        )

    # Re-validate the source config against the CURRENT schema before restoring.
    # The driver-published schema may have tightened since the source version
    # was written (e.g. the driver file was replaced), so a restore is a fresh
    # write that must satisfy today's schema, not the one in force historically.
    # The session gives its pooled connection back first, as in the create.
    await db.close()
    try:
        await _validate_config_for_device(device, source.connection_type, source.config)
    except ConfigValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    description = body.description
    if description is None:
        description = f"Restored from v{source.version_number}"

    new_version = DeviceConfigVersion(
        device_id=device_id,
        connection_type=source.connection_type,
        config=source.config,
        description=description,
        created_by=uuid.UUID(payload["sub"]),
        author_name=payload.get("username", ""),
        restored_from_id=source.id,
    )
    # See note in create_config_version: restore writes a draft, it does not
    # apply, so the current-config pointer stays where it was.
    await _commit_new_version(db, device_id, new_version)
    return DeviceConfigVersionDetail.model_validate(await _read_back_version(db, new_version.id))


@router.post(
    "/devices/{device_id}/config-versions/{version_id}/apply",
    response_model=DeviceConfigApplyResponse,
)
async def apply_config_version(
    device_id: uuid.UUID,
    version_id: uuid.UUID,
    payload: dict = Depends(get_current_user_payload),
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
):
    device = await _load_device(db, device_id)
    version = await _load_version(db, device_id, version_id)

    # The immediate apply forwards the caller's token to execution `POST
    # /execute`, which admits a non-admin `configure` only with an explicit
    # manage grant. Ask that same question here (issue #1092) instead of the
    # manage-or-reservation-owner widening the other config writes use, so a
    # reservation owner without a grant is refused up front rather than always
    # getting a failed apply back; such an owner can schedule the apply.
    if not _is_admin(payload):
        allowed = await _user_has_explicit_manage(payload["sub"], device_id, authorization)
        if not allowed:
            raise HTTPException(status_code=403, detail=IMMEDIATE_APPLY_FORBIDDEN_DETAIL)

    # A stored config nested past the request bound is never sent to execution
    # (CFG-VER-3, issue #1842): after authorization, before the driver gate, and so
    # before any job or execution call.
    _refuse_too_deep_config(version)

    # Driver-capability gate (issue #839): after authorization so an
    # unauthorized caller learns nothing new about the device's driver, and
    # before the call to execution below, so an apply that can never succeed
    # is refused up front rather than reaching the runner. Raises 409 with a
    # structured detail on refusal.
    _assert_driver_can_configure(device)

    url = f"{settings.execution_service_url.rstrip('/')}/execute"
    body = {
        "device_id": str(device.id),
        "action": "configure",
        "user_id": payload["sub"],
        "method_kwargs": version.config,
        # The version the configuration came from: execution stores the run's
        # arguments masked and reads them back from this version on a retry.
        "config_version_id": str(version.id),
    }
    headers = {"Authorization": authorization} if authorization else {}

    # The reads are done: hold no pooled connection while execution works.
    await db.commit()
    not_known: str | None = None
    try:
        async with httpx.AsyncClient(timeout=execute_timeout()) as client:
            resp = await client.post(url, json=body, headers=headers)
    except NOT_SENT_ERRORS as exc:
        return DeviceConfigApplyResponse(
            version_id=version.id,
            run_id=None,
            status="failed",
            error=unreachable_error(exc),
        )
    except httpx.HTTPError as exc:
        unreachable_error(exc)
        not_known = f"no answer from execution, {type(exc).__name__}"
    else:
        # A 500 says nothing about the run: it may come before or after the driver call.
        if resp.status_code == 500:
            not_known = refusal_error(resp)
    if not_known is not None:
        # The configuration may have been applied, or may still be (issue #2296).
        return DeviceConfigApplyResponse(
            version_id=version.id,
            run_id=None,
            status="unknown",
            error=OUTCOME_NOT_KNOWN_ERROR.format(why=not_known),
        )

    if resp.status_code >= 400:
        # HERD-authored text only (issue #1093): the status, plus a structured
        # detail's message; the raw body is logged, never returned.
        return DeviceConfigApplyResponse(
            version_id=version.id,
            run_id=None,
            status="failed",
            error=refusal_error(resp),
        )

    # One success rule for both apply paths (issue #1094, apply_outcome): a 2xx
    # is a success only with a JSON object whose run status is SUCCESS, so a
    # missing status or a body that is not JSON is a failure here too.
    outcome = judge_success_answer(resp)

    if outcome.succeeded or outcome.run_id is not None:
        # Only a successful apply moves the device's current-config pointer; a
        # failed one leaves it on whatever was applied last (or NULL if none).
        # The scheduled path moves it by the same helper.
        if outcome.succeeded:
            await move_current_config_pointer(db, device.id, version.id, outcome.started_at)
        await record_run_on_version(db, version.id, outcome.run_id)
        await db.commit()

    return DeviceConfigApplyResponse(
        version_id=version.id,
        run_id=outcome.run_id,
        status=outcome.run_status,
        error=outcome.error,
    )
