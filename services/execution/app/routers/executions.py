from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from herd_common.acl import user_has_grant
from herd_common.auth import caller_id, make_auth_dependencies
from herd_common.column_text import ColumnText, column_text
from herd_common.config_redaction import redact_config
from herd_common.internal_auth import internal_token_matches
from herd_common.read_transaction import end_read_transaction
from herd_common.upstream_body import WRONG_FIELD, UpstreamBodyUnusable, read_json_body
from herd_common.validation_errors import (
    FORWARD_ENVELOPE_BYTES,
    LARGE_JSON_BODY_BYTES,
    extends_body_limit,
)
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models.execution_run import PORT_MAX_LENGTH, ExecutionRun, RunInitiator
from app.models.vlan_assignment import VlanAssignment
from app.schemas.command_log import CommandLogEntry
from app.schemas.execution import (
    DeviceCheckRequest,
    DeviceCheckResponse,
    ExecutionRunResponse,
    InternalExecuteRequest,
    ManualExecuteRequest,
    PaginatedExecutionRunResponse,
    RunOutcomeResponse,
)
from app.schemas.wiring_settle import WiringRowSettleRequest, WiringRowSettleResponse
from app.services import device_names, device_visibility
from app.services.driver_loader import (
    DriverPackageError,
    get_driver_config_schema,
    load_driver,
)
from app.services.dynamic_instance_service import count_live_rows
from app.services.execution_service import (
    STATUS_UNREACHABLE_ERROR,
    fetch_device,
    fetch_template,
    get_execution_run,
    list_command_log,
    list_execution_runs,
    run_driver_action,
    status_output_says_unreachable,
)
from app.services.l1_assignment_service import (
    all_assignments_for_reservation,
    get_wiring_state,
)
from app.services.l2_membership_service import all_memberships_for_reservation
from app.services.nats_consumer import WIRING_SYSTEM_USER
from app.services.route_service import all_route_assignments_for_reservation
from app.services.unreleased_ports import unreleased_port_holds
from app.services.vlan_define_retry import OwedDefine, owed_defines
from app.services.wiring.upstream import TransientUpstreamError
from app.services.wiring_retry_service import (
    WiringReservationFrozen,
    WiringReservationNotFrozen,
    is_retryable_failure,
    make_session_ctx_factory,
    reattempt_reservation,
    redrive_pinned_releases,
)
from app.services.wiring_settle import (
    SettleRefused,
    is_settled_by_hand,
    settle_token,
    settle_wiring_row,
)
from app.services.wiring_step import is_being_driven

logger = logging.getLogger(__name__)

# The admin re-drive of pinned release rows (issue #1199) answers this on a
# reservation whose wiring is not frozen (not ended, or unknown to execution).
# One fixed 503 detail for the manual retry and the admin re-drive; the failing call is
# named in the log by its class only.
UPSTREAM_UNAVAILABLE_DETAIL = "Upstream service unavailable"

REDRIVE_NOT_ENDED_DETAIL = (
    "Reservation wiring is not frozen; pinned release rows are re-driven only after "
    "the reservation has ended"
)

# A retry of a wiring run that joined a port to a VLAN (CFG-RUN-13).
RETRY_WIRING_JOIN_DETAIL = (
    "A port's VLAN join made by a reservation's wiring cannot be retried as a run; use Retry "
    "failed on the reservation's Wiring tab instead"
)

# Pinned: the by-id run reads answer an unknown run and a run on a device the
# caller may not see with this same detail.
RUN_NOT_FOUND_DETAIL = "Execution run not found"
# Fixed text, never the submitted action (issue #1458): the echo copied any value
# back, and a lone surrogate in it made the 422 a 500 (CFG-EXEC-6).
INTERNAL_EXECUTE_ACTION_DETAIL = "internal execute is restricted to action='configure'"

get_current_user_payload, require_admin = make_auth_dependencies(
    secret_key=settings.secret_key,
    algorithm=settings.algorithm,
)

router = APIRouter(tags=["executions"])


def _require_internal_token(x_internal_token: str = Header(None)) -> None:
    if not settings.internal_api_token:
        raise HTTPException(status_code=500, detail="Internal API token not configured")
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")


async def _user_has_acl_manage(
    user_id: str, device_id: uuid.UUID, authorization: str | None
) -> bool:
    """Ask the ACL service whether the caller has manage on this device.

    Returns False on any failure (network error, non-2xx response, malformed
    payload, or a JSON body that is not an object). The /execute admin path is
    the safety net so a closed-by-default failure here is the right policy.
    The check itself is herd_common.acl.user_has_grant, the one closed-by-default
    ACL reader (issue #1096: this copy used to raise on a non-object body).
    """
    if not authorization:
        return False
    return await user_has_grant(
        user_id=str(user_id),
        resource_type="device",
        resource_id=str(device_id),
        permission="manage",
        authorization=authorization,
        acl_service_url=settings.acl_service_url,
    )


def execute_initiator(payload: dict) -> RunInitiator:
    """The initiator of a run `POST /execute` writes (CFG-RUN-10).

    `api_token` exactly when the caller's JWT carries the claim `auth_source` equal to
    the string `api_token` (auth puts it in the token an API token is exchanged for and
    in no other), `user` for any other token, a login session's included.
    """
    if payload.get("auth_source") == "api_token":
        return RunInitiator.API_TOKEN
    return RunInitiator.USER


async def _user_owns_reservation(reservation_id: uuid.UUID, authorization: str | None) -> bool:
    """Ask the reservations service whether the caller owns this reservation.

    The reservations service's `GET /{id}` answers 200 only for the caller's own
    reservation (admins included) and 404 for everything else, so non-owners and
    non-existent IDs share the 404. Returns False on any failure, mirroring
    `_user_has_acl_manage`.
    """
    if not authorization:
        return False
    url = f"{settings.reservations_service_url.rstrip('/')}/{reservation_id}"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(url, headers={"Authorization": authorization})
    except httpx.HTTPError:
        return False
    return resp.status_code == 200


# Pinned: tests match on these exact strings (CFG-EXEC-3, issue #1112). The style
# follows inventory's RESERVATION_MISMATCH_ERROR.
EXECUTE_RESERVATION_MISMATCH_DETAIL = (
    "reservation_id must reference a reservation you own that includes this device"
)
EXECUTE_RESERVATION_MISMATCH_ADMIN_DETAIL = (
    "reservation_id must reference a reservation that includes this device"
)
EXECUTE_RESERVATION_UNAVAILABLE_DETAIL = (
    "Could not verify the reservation; nothing was run. Retry the request."
)


async def _assert_execute_reservation(
    reservation_id: uuid.UUID, device_id: uuid.UUID, payload: dict
) -> None:
    """Check a manual execute's `reservation_id` before anything runs (issue #1112).

    The run row is tagged with this id, so it must name a reservation that exists
    and holds the device, and, for a non-admin, one the caller owns (admins are
    exempt from ownership, not from existence or the device). One read answers
    all three: reservations' `GET /internal/by-device/{device_id}` (internal
    token) lists every reservation, of any status and any owner, whose device set
    holds the device, with its owner. The caller-token `GET /{id}` route cannot
    serve here because it answers only the caller's own reservations, admins
    included, so it cannot confirm an admin's id for another user's reservation.
    The answer is only compared, never returned.

    A reservation that is not listed, or a non-admin's reservation owned by
    someone else, is 422 with one detail per caller kind (a non-admin cannot tell
    the two apart). The check fails closed: no internal token, a transport error,
    a non-200, a body `read_json_body` refuses, or a body that is not a list of
    objects with string `id` and `user_id` is 503.
    """
    is_admin = payload.get("role") in ("admin", "superadmin")
    mismatch = (
        EXECUTE_RESERVATION_MISMATCH_ADMIN_DETAIL
        if is_admin
        else EXECUTE_RESERVATION_MISMATCH_DETAIL
    )
    if not settings.internal_api_token:
        raise HTTPException(status_code=503, detail=EXECUTE_RESERVATION_UNAVAILABLE_DETAIL)
    url = f"{settings.reservations_service_url.rstrip('/')}/internal/by-device/{device_id}"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(url, headers={"X-Internal-Token": settings.internal_api_token})
    except httpx.HTTPError as exc:
        logger.warning(
            "Reservation check for execute on device %s failed (%s)",
            device_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503, detail=EXECUTE_RESERVATION_UNAVAILABLE_DETAIL
        ) from None
    if resp.status_code != 200:
        logger.warning(
            "Reservation check for execute on device %s answered %s", device_id, resp.status_code
        )
        raise HTTPException(status_code=503, detail=EXECUTE_RESERVATION_UNAVAILABLE_DETAIL)
    try:
        rows = read_json_body(resp, expect=list)
        if not all(
            isinstance(row, dict)
            and isinstance(row.get("id"), str)
            and isinstance(row.get("user_id"), str)
            for row in rows
        ):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except UpstreamBodyUnusable as exc:
        logger.warning(
            "Reservation check for execute on device %s: unusable body (%s)", device_id, exc.reason
        )
        raise HTTPException(
            status_code=503, detail=EXECUTE_RESERVATION_UNAVAILABLE_DETAIL
        ) from None
    for row in rows:
        try:
            if uuid.UUID(row["id"]) != reservation_id:
                continue
        except ValueError:
            continue
        if is_admin or row["user_id"] == str(payload.get("sub")):
            return
        break
    raise HTTPException(status_code=422, detail=mismatch)


async def _authorize_runs_list(
    reservation_id: uuid.UUID | None = Query(None),
    payload: dict = Depends(get_current_user_payload),
    authorization: str | None = Header(None),
) -> set[uuid.UUID] | None:
    """Authorize GET /runs and resolve the caller's device visibility.

    Admins always pass and get None (no device filter). A non-admin must supply
    a reservation_id they own (the unscoped listing remains admin-only); that
    ownership check is the first gate. The caller's device-group visibility is
    then resolved once (`resolve_caller_visibility`, 503 when it cannot be
    answered), and the returned set limits the list to runs on devices the
    caller may see.
    """
    role = payload.get("role")
    if role in ("admin", "superadmin"):
        return None
    if reservation_id is None:
        raise HTTPException(status_code=403, detail="Admin access required")
    if not await _user_owns_reservation(reservation_id, authorization):
        raise HTTPException(status_code=403, detail="Reservation not owned by caller")
    return await device_visibility.resolve_caller_visibility(payload, authorization)


async def _authorize_run_read(
    run: ExecutionRun,
    payload: dict,
    authorization: str | None,
) -> None:
    """Admin always passes; a non-admin passes iff they own the run's reservation
    and may see the run's device.

    Same shape as GET /runs: reservation-owner reads are allowed when scoped to a
    reservation they hold. Runs with no reservation_id (e.g. ad-hoc device
    checks) remain admin-only. A run on a device outside the caller's
    device-group visibility answers exactly as an unknown run id does (404
    `RUN_NOT_FOUND_DETAIL`), and an unanswerable visibility lookup is 503.
    """
    role = payload.get("role")
    if role in ("admin", "superadmin"):
        return
    if run.reservation_id is None:
        raise HTTPException(status_code=403, detail="Admin access required")
    if not await _user_owns_reservation(run.reservation_id, authorization):
        raise HTTPException(status_code=403, detail="Reservation not owned by caller")
    visible = await device_visibility.resolve_caller_visibility(payload, authorization)
    if visible is not None and run.device_id not in visible:
        raise HTTPException(status_code=404, detail=RUN_NOT_FOUND_DETAIL)


# --- API Endpoints ---


@router.get("/runs", response_model=PaginatedExecutionRunResponse)
async def list_runs(
    device_id: uuid.UUID | None = Query(None),
    reservation_id: uuid.UUID | None = Query(None),
    status_filter: ColumnText | None = Query(None, alias="status"),
    created_after: datetime | None = Query(None),
    created_before: datetime | None = Query(None),
    initiator: list[RunInitiator] | None = Query(None),
    exclude_initiator: list[RunInitiator] | None = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    visible_device_ids: set[uuid.UUID] | None = Depends(_authorize_runs_list),
    db: AsyncSession = Depends(get_db),
):
    """List execution runs. Admin (any filter) or reservation owner (with reservation_id).

    A non-admin's list holds only runs on devices they may see; the filter is in
    the query, so `total` and paging count only those runs. `initiator` (repeatable)
    keeps runs started by any of the values named, `exclude_initiator` (repeatable)
    drops runs started by any of them; a value outside `RunInitiator` is 422.
    """
    items, total = await list_execution_runs(
        db,
        device_id=device_id,
        reservation_id=reservation_id,
        status_filter=status_filter,
        created_after=created_after,
        created_before=created_before,
        skip=skip,
        limit=limit,
        visible_device_ids=visible_device_ids,
        initiators=initiator,
        exclude_initiators=exclude_initiator,
    )
    return PaginatedExecutionRunResponse(items=items, total=total, skip=skip, limit=limit)


@router.get("/runs/{run_id}", response_model=ExecutionRunResponse)
async def get_run(
    run_id: uuid.UUID,
    _: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Get execution run detail. Admin only."""
    run = await get_execution_run(db, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Execution run not found")
    return run


@router.get("/runs/{run_id}/internal", response_model=RunOutcomeResponse)
async def get_run_outcome_internal(
    run_id: uuid.UUID,
    _: None = Depends(_require_internal_token),
    db: AsyncSession = Depends(get_db),
):
    """How a run ended, for the service that chose its id (issue #2296, CFG-RUN-12)."""
    run = await get_execution_run(db, run_id)
    if not run:
        raise HTTPException(status_code=404, detail=RUN_NOT_FOUND_DETAIL)
    return run


@router.get("/runs/{run_id}/commands", response_model=list[CommandLogEntry])
async def list_run_commands(
    run_id: uuid.UUID,
    payload: dict = Depends(get_current_user_payload),
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """List the per-command transcript for an execution run.

    Admin always. Non-admin reservation owners may read transcripts for runs
    tied to a reservation they hold, on a device they may see (the same rule as
    GET /runs; a hidden run answers as an unknown one, see _authorize_run_read).
    Returns an empty list for runs whose driver did not opt into command
    logging; the absence of rows is a property of the driver, not an error.
    """
    run = await get_execution_run(db, run_id)
    if not run:
        raise HTTPException(status_code=404, detail=RUN_NOT_FOUND_DETAIL)
    await _authorize_run_read(run, payload, authorization)
    return await list_command_log(db, run_id)


@router.get("/drivers/{driver_id}/config-schema")
async def get_driver_config_schema_endpoint(
    driver_id: uuid.UUID,
    sha256: Annotated[ColumnText, Query()],
    filename: str = Query(...),
    connection_type: str = Query(...),
    _: None = Depends(_require_internal_token),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Return a driver's published config schema. Internal token auth.

    Inventory owns the driver's sha256/filename/connection_type and passes them
    as query params (matching how run_driver_action already receives them), so
    this endpoint can resolve the cache via load_driver (a SHA256 hit avoids any
    re-download). The schema is captured once per SHA256 at load time; this just
    reads it back.

    Fail-open: if loading the driver fails (download/extract/validate error), we
    return has_schema=False rather than 5xx so inventory degrades to the
    registry instead of blocking a config write on a transient driver issue.
    """
    response = {
        "driver_id": str(driver_id),
        "sha256": sha256,
        "has_schema": False,
        "schema": None,
        "source": "none",
    }
    try:
        await load_driver(db, driver_id, sha256, filename, connection_type)
    except (DriverPackageError, ValueError, RuntimeError) as exc:
        logger.warning(
            "Could not load driver %s to read config schema: %s",
            driver_id,
            exc,
        )
        return response
    schema = await get_driver_config_schema(db, driver_id)
    if schema is not None:
        response["has_schema"] = True
        response["schema"] = schema
        response["source"] = "driver"
    return response


@router.post("/device-check", response_model=DeviceCheckResponse)
async def device_check(
    body: DeviceCheckRequest,
    _: None = Depends(_require_internal_token),
    db: AsyncSession = Depends(get_db),
):
    """Trigger a status check on a device. Internal token auth.

    The answer's `status` is the check's verdict on the device. It is the
    status run's own status and error, except when that run ended `SUCCESS`
    and its stored output says the device is unreachable
    (`status_output_says_unreachable`, the health poll's reading, issue #1702):
    then the answer is `FAILED` with the fixed `STATUS_UNREACHABLE_ERROR`, and
    the run row stays `SUCCESS`. `run_id` and `output` are the status run's
    either way. The answer is fixed before `logout` runs, so the logout run's
    outcome, an unexpected failure included, never changes it.
    """
    device_data = await fetch_device(body.device_id)
    template_data = await fetch_template(device_data["template_id"])

    # Execute login, then status, then logout.
    login_run = await run_driver_action(
        db, device_data, template_data, "login", body.user_id, initiator=RunInitiator.DEVICE_CHECK
    )
    if login_run.status != "SUCCESS":
        return DeviceCheckResponse(
            run_id=login_run.id,
            device_id=body.device_id,
            status="FAILED",
            error=login_run.error,
        )

    status_run = await run_driver_action(
        db, device_data, template_data, "status", body.user_id, initiator=RunInitiator.DEVICE_CHECK
    )

    # The answer is built from the status run BEFORE logout runs (issue #1702):
    # a logout whose sandbox call raises is finished by `_fail_run_unexpected`,
    # whose session rollback expires every loaded row, so reading `status_run`
    # after it would lazy-load outside the async context and fail the request.
    # Nothing logout does can change the answer.
    if status_run.status == "SUCCESS" and status_output_says_unreachable(status_run.output):
        answer = DeviceCheckResponse(
            run_id=status_run.id,
            device_id=body.device_id,
            status="FAILED",
            output=status_run.output,
            error=STATUS_UNREACHABLE_ERROR,
        )
    else:
        answer = DeviceCheckResponse(
            run_id=status_run.id,
            device_id=body.device_id,
            status=status_run.status,
            output=status_run.output,
            error=status_run.error,
        )

    await run_driver_action(
        db, device_data, template_data, "logout", body.user_id, initiator=RunInitiator.DEVICE_CHECK
    )

    return answer


@router.post("/execute", response_model=ExecutionRunResponse, status_code=status.HTTP_201_CREATED)
# Inventory's immediate apply and ai-orchestrator's commit forward a stored or
# admitted device configuration here inside `method_kwargs`; both admitted it
# through a large-JSON route (issues #1466, #1484).
@extends_body_limit(lambda: LARGE_JSON_BODY_BYTES + FORWARD_ENVELOPE_BYTES)
async def manual_execute(
    body: ManualExecuteRequest,
    payload: dict = Depends(get_current_user_payload),
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """Manually execute a driver action.

    Admins may execute any action. Non-admins are allowed iff:
      - action == "configure", AND
      - the caller has an ACL `manage` grant on this device.

    All other non-admin calls are rejected 403. A `reservation_id`, when given,
    must name a reservation that holds the device and, for a non-admin, that the
    caller owns (`_assert_execute_reservation`); it is checked before any device
    read, run row, or driver call.
    """
    role = payload.get("role", "user")
    if role not in ("admin", "superadmin"):
        if body.action != "configure":
            raise HTTPException(status_code=403, detail="Admin access required")
        allowed = await _user_has_acl_manage(payload["sub"], body.device_id, authorization)
        if not allowed:
            raise HTTPException(
                status_code=403,
                detail="Admin access or device manage grant required",
            )

    if body.reservation_id is not None:
        await _assert_execute_reservation(body.reservation_id, body.device_id, payload)

    device_data = await fetch_device(body.device_id)
    template_data = await fetch_template(device_data["template_id"])

    # Audit attribution comes from the JWT subject, NOT body.user_id. Without
    # this override, a caller could set body.user_id to anyone's UUID and frame
    # them in the execution_runs audit trail. body.user_id is left in the
    # schema for backwards compatibility with internal_execute (where it IS the
    # source of truth, trusted via INTERNAL_API_TOKEN).
    auditing_user_id = uuid.UUID(payload["sub"])
    run = await run_driver_action(
        db,
        device_data,
        template_data,
        body.action,
        auditing_user_id,
        reservation_id=body.reservation_id,
        port_a=body.port_a,
        port_b=body.port_b,
        method_kwargs=body.method_kwargs,
        dry_run=body.dry_run,
        config_version_id=body.config_version_id,
        initiator=execute_initiator(payload),
    )
    return run


@router.post(
    "/execute/internal",
    response_model=ExecutionRunResponse,
    status_code=status.HTTP_201_CREATED,
)
# Inventory's apply scheduler forwards a stored device configuration here inside
# `method_kwargs`, admitted through a large-JSON route (issues #1466, #1484).
@extends_body_limit(lambda: LARGE_JSON_BODY_BYTES + FORWARD_ENVELOPE_BYTES)
async def internal_execute(
    body: InternalExecuteRequest,
    _: None = Depends(_require_internal_token),
    db: AsyncSession = Depends(get_db),
):
    """Service-to-service execute endpoint (no user JWT).

    Used by the inventory scheduler to fire scheduled config-apply jobs. The
    INTERNAL_API_TOKEN header guards this path; access auditing relies on
    `body.user_id` (the original job creator) being recorded on the run.

    The action is locked to "configure" so this carve-out cannot be used to
    invoke arbitrary driver methods (delete, reboot, etc.) that the regular
    JWT-protected path would gate behind admin RBAC. Any other action returns
    422; the caller must use the user-facing /execute endpoint instead.
    """
    if body.action != "configure":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=INTERNAL_EXECUTE_ACTION_DETAIL,
        )
    device_data = await fetch_device(body.device_id)
    template_data = await fetch_template(device_data["template_id"])
    return await run_driver_action(
        db,
        device_data,
        template_data,
        body.action,
        body.user_id,
        reservation_id=body.reservation_id,
        port_a=body.port_a,
        port_b=body.port_b,
        method_kwargs=body.method_kwargs,
        dry_run=body.dry_run,
        config_version_id=body.config_version_id,
        initiator=RunInitiator.SCHEDULED_APPLY,
        run_id=body.run_id,
        start_by=body.start_by,
    )


# Pinned: tests match on these exact strings (CFG-RUN-7).
RETRY_NO_CONFIG_SOURCE_DETAIL = (
    "This run stores its configuration masked and names no config version to read it "
    "back from, so it cannot be retried; start a new run instead"
)
RETRY_CONFIG_NOT_RECOVERED_DETAIL = (
    "The configuration this run pushed could not be read back from its config version, "
    "so it cannot be retried; start a new run instead"
)
RETRY_CONFIG_UNAVAILABLE_DETAIL = (
    "Could not read the run's config version; nothing was retried. Retry the request."
)


async def _recover_masked_kwargs(run: ExecutionRun, authorization: str | None) -> dict:
    """Read back the full arguments of a run whose stored copy is masked.

    The run's `config_version_id` names where the configuration lives; it is read
    from inventory's config-version detail route with the retrying admin's own
    token, under the run's device, so a version of another device is not found.
    The version's configuration is accepted only when masking it gives exactly the
    stored copy, so a version that does not match what the run pushed is never
    retried in its place. No reference, an unknown version, a version whose stored
    config inventory refuses to answer (its 409), or a mismatch is 409; an answer that
    cannot be read (transport error, a non-200 other than 404 and 409, a body without
    a JSON object `config`) is 503.
    """
    raw_version_id = (run.input_params or {}).get("config_version_id")
    try:
        version_id = uuid.UUID(str(raw_version_id)) if raw_version_id else None
    except ValueError:
        version_id = None
    if version_id is None:
        raise HTTPException(status_code=409, detail=RETRY_NO_CONFIG_SOURCE_DETAIL)
    if not authorization:
        raise HTTPException(status_code=503, detail=RETRY_CONFIG_UNAVAILABLE_DETAIL)
    url = (
        f"{settings.inventory_service_url.rstrip('/')}/devices/{run.device_id}"
        f"/config-versions/{version_id}"
    )
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers={"Authorization": authorization})
    except httpx.HTTPError as exc:
        logger.warning(
            "Config version read for retry of run %s failed (%s)", run.id, type(exc).__name__
        )
        raise HTTPException(status_code=503, detail=RETRY_CONFIG_UNAVAILABLE_DETAIL) from None
    # A 404, and inventory's 409 for a version whose stored config it cannot answer
    # (CFG-VER-3), are permanent: no retry of the read changes them.
    if resp.status_code in (404, 409):
        raise HTTPException(status_code=409, detail=RETRY_CONFIG_NOT_RECOVERED_DETAIL)
    if resp.status_code != 200:
        logger.warning(
            "Config version read for retry of run %s answered %s", run.id, resp.status_code
        )
        raise HTTPException(status_code=503, detail=RETRY_CONFIG_UNAVAILABLE_DETAIL)
    try:
        config = read_json_body(resp, expect=dict).get("config")
        if not isinstance(config, dict):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except UpstreamBodyUnusable as exc:
        logger.warning(
            "Config version read for retry of run %s answered an unusable body (%s)",
            run.id,
            exc.reason,
        )
        raise HTTPException(status_code=503, detail=RETRY_CONFIG_UNAVAILABLE_DETAIL) from None
    if redact_config(config)[0] != (run.input_params or {}).get("method_kwargs"):
        raise HTTPException(status_code=409, detail=RETRY_CONFIG_NOT_RECOVERED_DETAIL)
    return config


@router.post("/runs/{run_id}/retry", response_model=ExecutionRunResponse)
async def retry_run(
    run_id: uuid.UUID,
    admin: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(None),
):
    """Retry a failed execution run. Admin only. A wiring pass's `add_to_vlan` is refused with
    409: the reservation's wiring retry drives the join.

    The new run keeps the original run's user (CFG-RUN-5); its initiator is `retry`
    and its `retried_by` is the retrying admin's JWT subject (CFG-RUN-10).
    """
    original = await get_execution_run(db, run_id)
    if not original:
        raise HTTPException(status_code=404, detail=RUN_NOT_FOUND_DETAIL)
    if original.status not in ("FAILED", "TIMEOUT"):
        raise HTTPException(status_code=400, detail="Only failed or timed-out runs can be retried")
    # A wiring join is driven only for a row committed first (WIRE-L2-9), which a run is not.
    if original.action == "add_to_vlan" and original.user_id == WIRING_SYSTEM_USER:
        raise HTTPException(status_code=409, detail=RETRY_WIRING_JOIN_DETAIL)
    input_params = original.input_params or {}
    # A retry repeats what the original run was, dry run included (issue #1091):
    # retrying a failed dry run for real would push a configuration nobody asked
    # to apply. A row without the record predates it, so its mode is unknown and
    # the retry is refused rather than guessed (fail closed).
    recorded_dry_run = input_params.get("dry_run")
    if not isinstance(recorded_dry_run, bool):
        raise HTTPException(
            status_code=409,
            detail=(
                "This run does not record whether it was a dry run, so it cannot be "
                "retried; start a new run instead"
            ),
        )

    # The reads of other services below hold no pooled connection (CFG-EXEC-24).
    await end_read_transaction(db)

    # Recover method_kwargs. A row whose stored copy is masked is read back from
    # its config version (CFG-RUN-7); any other row stored its arguments as sent
    # (nothing needed masking, or the row predates masking).
    if input_params.get("method_kwargs_redacted") is True:
        original_kwargs = await _recover_masked_kwargs(original, authorization)
    else:
        original_kwargs = input_params.get("method_kwargs")
    raw_version_id = input_params.get("config_version_id")
    try:
        config_version_id = uuid.UUID(str(raw_version_id)) if raw_version_id else None
    except ValueError:
        config_version_id = None

    device_data = await fetch_device(original.device_id)
    template_data = await fetch_template(device_data["template_id"])

    run = await run_driver_action(
        db,
        device_data,
        template_data,
        original.action,
        original.user_id,
        reservation_id=original.reservation_id,
        port_a=original.port_a,
        port_b=original.port_b,
        method_kwargs=original_kwargs,
        dry_run=recorded_dry_run,
        config_version_id=config_version_id,
        initiator=RunInitiator.RETRY,
        retried_by=uuid.UUID(admin["sub"]),
    )
    return run


# --- Per-connection wiring status and retry (ADR 0007 Decision 6, #345 P3b phase 4) ---


class WiringConnectionStatus(BaseModel):
    """One wiring-ledger row projected for the wiring-status surface.

    Layered since ADR 0009 phase 8 (Decision 7, issue #416), mirroring
    WiringRetryOutcome: `layer` is "l1" for an l1_connection_assignments cross-connect
    row (the original shape: port_a/port_b always populated, physical_connection_id
    when recorded), "l2" for an l2_port_assignments VLAN membership row
    (port/vlan_assignment_id/vlan populated), or "l3" for a route_assignments
    per-switch route pin (route_count populated, no port fields). The layer-specific
    fields are optional and serialize as null on rows they do not apply to; existing
    L1 consumers read the same fields they always did.

    `intended` (ADR 0009 Decision 2, issue #369; additive field) is the direction
    the row's last write was attempting: ACTIVE for a connect/build, RELEASED for
    a disconnect/release. It lets a caller distinguish a FAILED build (still needs
    to connect) from a FAILED teardown (still needs to disconnect) instead of the
    row's status alone, which is FAILED either way.

    `in_progress` (additive field) is true while a pass is driving the row's change, in the
    direction of `intended` (a FAILED row under a live claim, WIRE-STATUS-4): the switch was
    asked, or is about to be, and the result is not recorded yet, so the row has not failed.

    `switch_name` (issue #2139; additive field) is the name of the switch the row is
    on, read from inventory once per status read (`device_names.fetch_device_names`),
    so a person reads the unit's name instead of its id. It is null when the name
    could not be read: the read fails open, so the rows still answer.

    `settle_token` (additive) is what an admin sends back to settle this FAILED row by hand
    once the reservation has ended, null on any other row. `settled_by_hand` (additive) is
    true for a RELEASED row an admin settled so: HERD drove no removal for it, and
    `last_error` holds the recorded text (WIRE-STATUS-14).
    """

    id: uuid.UUID
    switch_device_id: uuid.UUID
    # The switch's name as inventory answers it, for a person to read (issue #2139,
    # additive); null when the name could not be read (WIRE-STATUS-11, WIRE-STATUS-12).
    switch_name: str | None = None
    layer: str = "l1"
    # L1 cross-connect fields (present for layer "l1").
    port_a: str | None = None
    port_b: str | None = None
    physical_connection_id: uuid.UUID | None = None
    # L2 membership fields (present for layer "l2"). `vlan` is the allocated fabric
    # VLAN number, or null while the row's allocation is the parked placeholder. `port` is null
    # on a row that is about the VLAN on the switch and no port (WIRE-STATUS-15).
    port: str | None = None
    vlan_assignment_id: uuid.UUID | None = None
    vlan: int | None = None
    # L3 route-pin summary field (present for layer "l3").
    route_count: int | None = None
    status: str
    intended: str
    attempts: int
    last_error: str | None = None
    retryable: bool
    in_progress: bool = False
    created_at: datetime | None = None
    released_at: datetime | None = None
    settle_token: str | None = None
    settled_by_hand: bool = False


class WiringStatusResponse(BaseModel):
    """The reservation's layered applied wiring state plus its wiring-state markers.

    `connections` carries one row per wiring-ledger entry across all three layers
    (L1 cross-connects, then L2 VLAN memberships, then L3 route pins), each tagged
    with `layer`.
    """

    reservation_id: uuid.UUID
    last_applied_fork_version: int | None = None
    frozen: bool
    connections: list[WiringConnectionStatus]


class WiringRetryOutcome(BaseModel):
    """The result of reattempting (or classifying) one FAILED connection, membership, or pin.

    Layered since ADR 0009 phases 4-5 (issue #416): `layer` is "l1" for a cross-connect row
    (the unchanged shape, port_a/port_b/physical_connection_id populated), "l2" for a VLAN
    membership row (port/vlan_assignment_id/vlan populated), or "l3" for a per-switch route
    pin (route_count populated, no port fields). The layer-specific fields are optional so a
    row omits the ones that do not apply; existing L1 consumers read the same fields they
    always did.

    `outcome` is seven-valued: "reconnected", "released", "superseded", "still_failed",
    "not_retryable", "frozen", and (issue #817) "in_progress", meaning the other retry
    channel holds this row's drive claim so this call drove nothing for it. It is a
    plain string, not an enum, so the added value does not change the published schema.
    """

    id: uuid.UUID
    switch_device_id: uuid.UUID
    layer: str = "l1"
    # L1 cross-connect fields (present for layer "l1").
    port_a: str | None = None
    port_b: str | None = None
    physical_connection_id: uuid.UUID | None = None
    # L2 membership fields (present for layer "l2").
    port: str | None = None
    vlan_assignment_id: uuid.UUID | None = None
    vlan: int | None = None
    # L3 route-pin summary field (present for layer "l3").
    route_count: int | None = None
    outcome: str
    status: str
    attempts: int
    last_error: str | None = None


class WiringRetryResponse(BaseModel):
    """Per-connection outcomes of a manual wiring retry."""

    reservation_id: uuid.UUID
    results: list[WiringRetryOutcome]


def _settle_fields(layer: str, row) -> dict:
    """What the status answer says about settling a row by hand (WIRE-STATUS-14)."""
    return {
        "settle_token": settle_token(layer, row) if row.status == "FAILED" else None,
        "settled_by_hand": is_settled_by_hand(row),
    }


def _owed_define_row(owed: OwedDefine) -> WiringConnectionStatus:
    """The row of a switch the reservation's traffic crosses and its VLAN is not on: in progress
    while a pass creates it and before the first one has asked, else `FAILED`. It has no port and
    nothing an admin could settle: it is gone once the VLAN is on the switch, or the reservation
    has let go of the switch or has ended."""
    return WiringConnectionStatus(
        id=owed.id,
        switch_device_id=uuid.UUID(owed.switch_id),
        layer="l2",
        vlan_assignment_id=owed.row.id,
        vlan=owed.row.vlan_id,
        in_progress=owed.in_progress,
        status="FAILED",
        intended="ACTIVE",
        attempts=owed.record.attempts,
        last_error=owed.record.last_error,
        retryable=owed.retryable,
        created_at=owed.row.created_at,
    )


@router.get(
    "/internal/reservations/{reservation_id}/wiring-status",
    response_model=WiringStatusResponse,
)
async def internal_wiring_status(
    reservation_id: uuid.UUID,
    _: None = Depends(_require_internal_token),
    db: AsyncSession = Depends(get_db),
):
    """Layered per-connection wiring status for a reservation (ADR 0009 Decision 7).

    A switch that lacks the VLAN of one of the reservation's allocations, and on which none of its
    ports waits for it, has a row of its own beside those of the ledgers, in layer "l2" with
    `port` null (`_owed_define_row`, WIRE-STATUS-15).

    Service-to-service (X-Internal-Token); reservations proxies it as an owner-gated
    user endpoint. Returns every wiring-ledger row across the three layers, each tagged
    with `layer`: l1_connection_assignments cross-connects, l2_port_assignments VLAN
    memberships, and route_assignments per-switch route pins (ACTIVE applied state,
    RELEASED history, and FAILED rows alike), plus last_applied_fork_version and frozen
    from reservation_wiring_state. A reservation with no rows and no state row is the
    empty/pre-apply case: an empty connection list, null version, not frozen. Each row
    carries `retryable` so a caller can distinguish a driver failure (hardware-retryable)
    from a pinned unresolvable/not-a-simple-chain intent (recovery is a re-save), and
    `switch_name`, its switch's name from one batched inventory read per call, which
    fails open to null (issue #2139, WIRE-STATUS-11, WIRE-STATUS-12).
    """
    rows = await all_assignments_for_reservation(db, reservation_id)
    l2_rows = await all_memberships_for_reservation(db, reservation_id)
    l3_rows = await all_route_assignments_for_reservation(db, reservation_id)
    state = await get_wiring_state(db, reservation_id)

    connections = [
        WiringConnectionStatus(
            id=row.id,
            switch_device_id=row.switch_device_id,
            layer="l1",
            port_a=row.port_a,
            port_b=row.port_b,
            physical_connection_id=row.physical_connection_id,
            in_progress=is_being_driven(row),
            status=row.status,
            intended=row.intended,
            attempts=row.attempts,
            last_error=row.last_error,
            retryable=(row.status == "FAILED" and is_retryable_failure(row.last_error)),
            created_at=row.created_at,
            released_at=row.released_at,
            **_settle_fields("l1", row),
        )
        for row in rows
    ]

    # Resolve each membership's allocated fabric VLAN number for display. A row whose
    # allocation is the parked nil-UUID placeholder, or whose vlan_assignment no longer
    # resolves, reports vlan null (the retry channel re-resolves it before driving).
    if l2_rows:
        va_ids = {row.vlan_assignment_id for row in l2_rows}
        va_result = await db.execute(select(VlanAssignment).where(VlanAssignment.id.in_(va_ids)))
        vlan_by_va = {v.id: v.vlan_id for v in va_result.scalars().all()}
    else:
        vlan_by_va = {}
    connections.extend(
        WiringConnectionStatus(
            id=row.id,
            switch_device_id=row.switch_device_id,
            layer="l2",
            port=row.port,
            vlan_assignment_id=row.vlan_assignment_id,
            vlan=vlan_by_va.get(row.vlan_assignment_id),
            in_progress=is_being_driven(row),
            status=row.status,
            intended=row.intended,
            attempts=row.attempts,
            last_error=row.last_error,
            retryable=(row.status == "FAILED" and is_retryable_failure(row.last_error)),
            created_at=row.created_at,
            released_at=row.released_at,
            **_settle_fields("l2", row),
        )
        for row in l2_rows
    )
    connections.extend(map(_owed_define_row, await owed_defines(db, reservation_id)))
    connections.extend(
        WiringConnectionStatus(
            id=row.id,
            switch_device_id=row.device_id,
            layer="l3",
            route_count=len(row.routes or []),
            in_progress=is_being_driven(row),
            status=row.status,
            intended=row.intended,
            attempts=row.attempts,
            last_error=row.last_error,
            retryable=(row.status == "FAILED" and is_retryable_failure(row.last_error)),
            created_at=row.created_at,
            released_at=row.released_at,
            **_settle_fields("l3", row),
        )
        for row in l3_rows
    )

    last_applied_fork_version = state.last_applied_fork_version if state else None
    frozen = bool(state.frozen) if state else False

    # Every database read is done and every row is built, so the session gives its
    # pooled connection back before the name read waits on inventory (up to
    # SWITCH_NAMES_DEADLINE_SECONDS on every poll), following the precedent of #1416
    # (inventory's driver download) and #1417 (cabling's topology export). close(), not
    # rollback(): nothing loaded is expired, though nothing after this line reads it.
    await db.close()

    # One batched name read for every switch the rows are on (issue #2139). It fails
    # open: no name read leaves every switch_name null and the rows still answer.
    names = await device_names.fetch_device_names(c.switch_device_id for c in connections)
    for connection in connections:
        connection.switch_name = names.get(connection.switch_device_id)

    return WiringStatusResponse(
        reservation_id=reservation_id,
        last_applied_fork_version=last_applied_fork_version,
        frozen=frozen,
        connections=connections,
    )


# The most ports one unreleased-ports query names (ADR 0019 phase 1).
UNRELEASED_PORTS_MAX = 200

# What the unreleased-ports route adds to MAX_REQUEST_BODY_BYTES: its largest body, as
# compact JSON at the body-limit guard's 6 bytes a character of a free string
# (tests/unit/test_request_body_limit_wiring.py, SIZED_JSON_ROUTES, which checks this
# against the schema's own estimate). One entry, {"device_id":"","port":""} (26 bytes)
# around a 36-character UUID and a port of PORT_MAX_LENGTH (255) characters at 6 bytes
# each (1530), is 26 + 36 + 1530 = 1592 bytes. UNRELEASED_PORTS_MAX (200) entries, the
# 199 commas between them, and {"ports":[]} (12 bytes) come to
# 200 * 1592 + 199 + 12 = 318611 bytes. Added in full, so the largest body passes at any
# setting the service accepts (OPS-VALID-10), and no more than that.
UNRELEASED_PORTS_BODY_BYTES = (
    len('{"ports":[]}')
    + (UNRELEASED_PORTS_MAX - 1)
    + UNRELEASED_PORTS_MAX * (len('{"device_id":"","port":""}') + 36 + 6 * PORT_MAX_LENGTH)
)


class WiringPortRef(BaseModel):
    """One switch port, by its device id and its port name."""

    device_id: uuid.UUID
    port: column_text(PORT_MAX_LENGTH)


class UnreleasedPortsRequest(BaseModel):
    """The ports cabling asks about, 1 to UNRELEASED_PORTS_MAX of them."""

    ports: list[WiringPortRef] = Field(min_length=1, max_length=UNRELEASED_PORTS_MAX)


class UnreleasedPortHold(BaseModel):
    """One reservation's wiring row, not released, on one asked port at one layer."""

    device_id: uuid.UUID
    port: str
    reservation_id: uuid.UUID
    layer: Literal["L1", "L2", "L3"]


class UnreleasedPortsResponse(BaseModel):
    held: list[UnreleasedPortHold]


@router.post(
    "/internal/wiring/unreleased-ports",
    response_model=UnreleasedPortsResponse,
)
# 200 ports of up to 255 characters each can pass the default body limit at the guard's
# 6 bytes a character; the route adds exactly its largest body (see above).
@extends_body_limit(lambda: UNRELEASED_PORTS_BODY_BYTES)
async def internal_unreleased_ports(
    body: UnreleasedPortsRequest,
    _: None = Depends(_require_internal_token),
    db: AsyncSession = Depends(get_db),
):
    """The wiring rows not yet released on a set of ports (ADR 0019 phase 1).

    Service-to-service (X-Internal-Token). Cabling asks before it makes a connection
    shared, and refuses while any asked port is held. `held` has one entry per port,
    reservation, and layer (`L1`, `L2`, `L3`) with a wiring row in any status other
    than RELEASED, sorted by device_id, port, layer, and reservation_id, and is empty
    when none (`unreleased_port_holds`). No ports, or more than UNRELEASED_PORTS_MAX, is
    422. A read: it changes nothing.
    """
    held = await unreleased_port_holds(db, [(ref.device_id, ref.port) for ref in body.ports])
    return UnreleasedPortsResponse(held=held)


class DynamicInstanceLiveCount(BaseModel):
    """How many live dynamic-instance ledger rows name one template or one hypervisor."""

    live_rows: int


# The 422 of a live-count query that does not name exactly one of the two keys.
LIVE_COUNT_KEY_DETAIL = "Name exactly one of template_id or hypervisor_id"


@router.get(
    "/internal/dynamic-instances/live-count",
    response_model=DynamicInstanceLiveCount,
)
async def internal_dynamic_instance_live_count(
    template_id: uuid.UUID | None = Query(None),
    hypervisor_id: uuid.UUID | None = Query(None),
    _: None = Depends(_require_internal_token),
    db: AsyncSession = Depends(get_db),
):
    """The number of live (`CREATING` or `ACTIVE`) ledger rows naming a template or a
    hypervisor (DYN-HOLD-1, issues #2004 and #2005).

    Service-to-service (X-Internal-Token, never a user's JWT). Inventory asks it before
    it commits a change of a dynamic template's driver or hypervisor, a template delete,
    or a hypervisor delete, and refuses the write while the answer is not 0. Exactly one
    of `template_id` and `hypervisor_id` is named; anything else is 422. Read from the
    partial indexes on live rows (`count_live_rows`).
    """
    if (template_id is None) == (hypervisor_id is None):
        raise HTTPException(status_code=422, detail=LIVE_COUNT_KEY_DETAIL)
    live_rows = await count_live_rows(db, template_id=template_id, hypervisor_id=hypervisor_id)
    return DynamicInstanceLiveCount(live_rows=live_rows)


@router.post(
    "/internal/reservations/{reservation_id}/wiring/retry",
    response_model=WiringRetryResponse,
)
async def internal_wiring_retry(
    reservation_id: uuid.UUID,
    _: None = Depends(_require_internal_token),
):
    """Reattempt a reservation's hardware-retryable FAILED cross-connects now.

    Service-to-service (X-Internal-Token); reservations proxies it as an owner-gated,
    ACTIVE-only user endpoint. Reattempts every retryable FAILED row through the same
    driver machinery the consumer uses, flipping a row ACTIVE on success and
    accumulating attempts/last_error on a repeat failure. A row whose reason is a pinned
    unresolvable/not-a-simple-chain intent is reported "not_retryable" without a driver
    call (Decision 5). A frozen reservation refuses retry (409). An upstream resolve
    failure during the APPLY (inventory/cabling 5xx) maps to 503; a failure of the
    build-intent revalidation fetch (issue #491) instead fails closed per row, which
    is reported "still_failed" with nothing driven, so the endpoint stays usable for
    the release-direction rows.

    Runs against fresh sessions (the driver apply opens its own), so it does not use the
    request-scoped db handle.
    """
    get_db_session = make_session_ctx_factory()
    try:
        return await reattempt_reservation(reservation_id, get_db_session)
    except WiringReservationFrozen:
        raise HTTPException(
            status_code=409,
            detail="Reservation wiring is frozen; retry is not allowed",
        )
    except TransientUpstreamError as exc:
        logger.warning(
            "wiring retry: an upstream read failed (%s) for reservation %s",
            type(exc).__name__,
            reservation_id,
        )
        raise HTTPException(status_code=503, detail=UPSTREAM_UNAVAILABLE_DETAIL)


@router.post(
    "/reservations/{reservation_id}/wiring/redrive-pinned-releases",
    response_model=WiringRetryResponse,
)
async def redrive_pinned_release_rows(
    reservation_id: uuid.UUID,
    payload: dict = Depends(require_admin),
):
    """Re-drive, once, the pinned release rows of an ended reservation. Admin only.

    Issue #1199 (owner decision, option 2). A disconnect, VLAN leave, or route removal
    that failed because the switch's driver package was broken or its template was
    missing carries a pinned reason, which no retry channel drives, and once the
    reservation has ended a fork re-save is not available either. After the package
    or template is fixed, an admin calls this to drive exactly those rows in their
    release direction (`redrive_pinned_releases`); nothing else is driven. Each row is
    claimed before its driver call, so two concurrent calls never drive one row twice:
    the second reports it `in_progress`. A row that is released is not driven again.

    Answers 200 with the per-row outcomes (the manual retry's shape, an empty list when
    no row qualifies), 409 when the reservation's wiring is not frozen, and 503 when an
    inventory read fails while the rows are applied. Gated by `require_admin`, the
    gate of execution's other admin-only retry (`POST /runs/{id}/retry`): 401 without
    a valid token, 403 for a user who is not an admin or superadmin. Runs against
    fresh sessions, like the internal retry route.
    """
    get_db_session = make_session_ctx_factory()
    try:
        result = await redrive_pinned_releases(reservation_id, get_db_session)
    except WiringReservationNotFrozen:
        raise HTTPException(status_code=409, detail=REDRIVE_NOT_ENDED_DETAIL)
    except TransientUpstreamError as exc:
        logger.warning(
            "wiring retry: an upstream read failed (%s) for reservation %s",
            type(exc).__name__,
            reservation_id,
        )
        raise HTTPException(status_code=503, detail=UPSTREAM_UNAVAILABLE_DETAIL)
    outcomes: dict[str, int] = {}
    for row in result["results"]:
        outcomes[row["outcome"]] = outcomes.get(row["outcome"], 0) + 1
    logger.info(
        "Pinned release re-drive for reservation %s by %s: %s",
        reservation_id,
        payload.get("sub"),
        outcomes,
        extra={
            "action": "wiring_pinned_release_redrive",
            "reservation_id": str(reservation_id),
            "actor_id": str(payload.get("sub")),
            "rows": len(result["results"]),
        },
    )
    return result


@router.post(
    "/reservations/{reservation_id}/wiring/{layer}/{row_id}/settle",
    response_model=WiringRowSettleResponse,
)
async def settle_wiring_row_by_hand(
    reservation_id: uuid.UUID,
    layer: Literal["l1", "l2", "l3"],
    row_id: uuid.UUID,
    body: WiringRowSettleRequest,
    payload: dict = Depends(require_admin),
):
    """Settle one FAILED wiring row of an ended reservation by hand. Admin only.

    For a row HERD drives no more: its switch is gone from inventory, or a build is still
    pending after the reservation has ended. Check the switch first. HERD drives no removal for the
    row: it becomes RELEASED with the reason and the admin's user id, which the
    reservation's owner can read.

    On L2 the VLAN allocation is then released when no other row names it, and its VLAN
    deleted on the switches where HERD created it, inside this request, so the call can take
    minutes. If the connection drops, the row may already be settled: read the wiring
    status, and send the same call again. On a row settled this way it writes nothing,
    answers `already_settled`, and runs the allocation check again.

    Refused with 404 for a row that is not this reservation's on this layer, and with 409
    when the reservation has not ended, or when the row is ACTIVE, was RELEASED by anything
    else, is being driven, or changed since `settle_token` was read. A refused call writes
    nothing.
    """
    try:
        return await settle_wiring_row(
            reservation_id,
            layer,
            row_id,
            caller_id(payload),
            body,
            make_session_ctx_factory(),
        )
    except SettleRefused as refused:
        raise HTTPException(status_code=refused.status_code, detail=refused.detail) from None
