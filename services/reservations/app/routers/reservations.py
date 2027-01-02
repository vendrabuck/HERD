import asyncio
import contextlib
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from herd_common.column_text import ColumnText
from herd_common.fork_canvas_origin import CanvasOrigin
from herd_common.fork_device_set import FORK_DEVICE_SET_CHANGED_ERROR
from herd_common.fork_write_order import FORK_WRITE_EXPIRED_ERROR, WriteOrder
from herd_common.internal_auth import internal_token_matches
from herd_common.json_depth import JSON_OBJECT_MAX_DEPTH
from herd_common.reservation_names import (
    NAMES_PATH,
    ReservationName,
    ReservationNamesRequest,
    may_see_reservation,
    purpose_as_name,
)
from herd_common.timeutil import to_utc_instant
from herd_common.upstream_body import (
    UpstreamBodyUnusable,
    read_json_body,
    read_relayed_body,
)
from herd_common.validation_errors import (
    FORWARD_ENVELOPE_BYTES,
    LARGE_JSON_BODY_BYTES,
    extends_body_limit,
)
from pydantic import AwareDatetime, BaseModel, field_validator
from sqlalchemy import and_, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.dependencies.auth import get_current_user_payload, require_admin
from app.models.reservation import Reservation, ReservationDevice, ReservationStatus
from app.schemas.reservation import (
    UTC_RANGE_TEXT,
    AvailabilityRequest,
    AvailabilityResponse,
    AvailabilityResponseWithHolders,
    BusyRun,
    BusyRunWithHolders,
    ConflictingDevice,
    ConflictingDeviceWithoutTimes,
    DeviceAvailability,
    DeviceAvailabilityWithHolders,
    HeldDevicesResponse,
    LongRunningDeclaration,
    OwnerDeviceAccessResponse,
    OwnsActiveResponse,
    PaginatedReservationResponse,
    ProvisionResultRequest,
    ProvisionResultResponse,
    PurposeCategoriesResponse,
    PurposeCategoryUpdate,
    ReservationActivity,
    ReservationActivitySummary,
    ReservationCreate,
    ReservationInternalStatus,
    ReservationResponse,
    ReservationUpdate,
    UtilizationReport,
)
from app.services.activity_service import (
    ACTIVITY_SCOPE,
    page_activity,
    record_fork_save_activity,
    reservation_activity,
)
from app.services.fork_device_set import DeviceSet, DeviceSetKeptChanging, for_device_set
from app.services.fork_instances import instances_drawn
from app.services.purpose_service import validate_purpose_category
from app.services.reporting_service import (
    TransitGearUnavailable,
    build_utilization_report,
    device_names_from_fleet,
    fetch_execution_run_count,
    fetch_fleet_devices,
    fetch_health_poll_run_count,
    fetch_user_groups_map,
    report_to_csv,
    rollup_activity_by_group,
    rollup_by_group,
)
from app.services.reservation_service import (
    FORK_DRAFT_APPLY_SECONDS,
    FORK_SAVE_APPLY_SECONDS,
    FORK_WRITE_MARGIN_SECONDS,
    OWNER_CANNOT_SEE_ADDED_DEVICES,
    OWNER_VISIBILITY_UNAVAILABLE,
    PURPOSE_CATEGORY_NONE,
    AddedDevicesNotVisible,
    AddedDevicesNotVisibleToOwner,
    LongRunningStatusRefused,
    OwnerVisibilityUnavailable,
    OwnerVisibleDeviceIds,
    RefusalNamingIds,
    ReservationListFilters,
    TopologyDeviceNotMember,
    TopologyNotAsSeen,
    TopologyRoutingIntentInvalid,
    WindowConflict,
    _cabling_fork_call,
    _end_read_transaction,
    _execution_wiring_call,
    _is_uuid_text,
    _lazy_create_reservation_fork,
    apply_provision_result,
    cancel_reservation,
    clear_long_running,
    create_reservation,
    declare_long_running,
    device_holds,
    fork_canvas_device_ids,
    get_reservation,
    get_reservation_owned_or_admin,
    judge_fork_canvas_devices_for_owner,
    judged_devices_or_all_exclusive,
    list_all_reservations,
    list_calendar_reservations,
    list_user_reservations,
    owner_device_access,
    release_reservation,
    reservations_by_ids,
    set_purpose_category,
    stage_wiring_changed,
    update_reservation,
)
from app.services.upstream_failure import failure_label, unavailable_detail

logger = logging.getLogger(__name__)

# Default reservation statuses for the fleet-utilization section. Includes
# ACTIVE (unlike the legacy sections' COMPLETED-only default) so a window
# touching the present does not under-report in-flight usage.
FLEET_DEFAULT_STATUS_FILTER = [ReservationStatus.ACTIVE, ReservationStatus.COMPLETED]

router = APIRouter(tags=["reservations"])
bearer_scheme = HTTPBearer()

# Sortable fields on the reservations list (issue #844): an explicit allowlist so
# an unrecognized sort_by is a 422 (FastAPI's Literal validation) rather than a
# silent no-op or an SQL-injection-shaped free-text column name. Kept as a
# module-level Literal (not an app/schemas/ enum) since it is query-param-only,
# never a response field. sort_by/sort_dir default to today's ordering
# (created_at desc); see reservation_service._reservation_order_by for the
# ORDER BY it builds and its id tiebreak.
ReservationSortField = Literal[
    "start_time", "end_time", "status", "purpose_category", "user_id", "created_at"
]
ReservationSortDir = Literal["asc", "desc"]


def _as_utc(value: datetime | None, name: str) -> datetime | None:
    """Normalize a list filter, calendar, or report bound to UTC (issues #959, #1523).

    Postgres compares timestamptz by instant, but SQLite compares the stored text, so
    an offset like +05:00 must be converted before it reaches the query for both
    dialects to agree. The report routes read UTC dates off their bounds (the day
    section, the CSV file name), so they convert too. A naive value is taken as UTC,
    never as the host's local zone (which is what astimezone would assume); the
    calendar and report routes admit one, the list filters are AwareDatetime.

    A value near datetime's limits can have no UTC equivalent
    (0001-01-01T00:00:00+05:00 is before year 1 in UTC, 9999-12-31T23:00:00-05:00
    after year 9999), and converting it raises OverflowError. That is the caller's
    input, so it is a 422 naming the query parameter `name`, never a 500.
    """
    if value is None:
        return None
    try:
        return to_utc_instant(value)
    except OverflowError:
        raise HTTPException(
            status_code=422,
            detail=f"{name} must fall between {UTC_RANGE_TEXT} once converted to UTC",
        ) from None


@router.post("/", response_model=ReservationResponse, status_code=status.HTTP_201_CREATED)
# The /api/v1 facade and ai-orchestrator's commit build this body from one they
# admitted, adding defaults and normalized datetimes (issue #1466).
@extends_body_limit(lambda: FORWARD_ENVELOPE_BYTES)
async def create_new_reservation(
    body: ReservationCreate,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    user_id = uuid.UUID(payload["sub"])
    username = payload.get("username", "")
    role = payload.get("role", "user")

    # Non-admin users can only reserve visible devices
    if role not in ("admin", "superadmin"):
        visible = await _fetch_visible_device_ids(user_id, credentials.credentials)
        if visible is not None:
            invisible = [str(d) for d in body.device_ids if str(d) not in visible]
            if invisible:
                raise HTTPException(
                    status_code=403,
                    detail="You do not have access to one or more requested devices",
                )

    try:
        reservation = await create_reservation(
            db, body, user_id, credentials.credentials, username=username
        )
    except TopologyNotAsSeen as exc:
        raise HTTPException(status_code=409, detail=exc.detail)
    except TopologyDeviceNotMember as exc:
        raise HTTPException(
            status_code=422,
            detail={"error": "topology_device_not_member", "device_ids": exc.device_ids},
        )
    except TopologyRoutingIntentInvalid as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "topology_routing_intent_invalid",
                "invalid_routes": exc.invalid_routes,
                "message": str(exc),
            },
        )
    except ValueError as exc:
        return _refusal_response(exc, 422)
    except WindowConflict as exc:
        return _window_conflict_response(exc, is_admin=_is_admin_role(role))
    except LookupError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=unavailable_detail(exc))
    return reservation


# The most reservation ids one list read may name (issue #2164, RES-LIST-16), as
# cabling's topology list caps its `id` filter (TOPO-LIST-7).
RESERVATION_LIST_MAX_IDS = 100


@router.get("/", response_model=PaginatedReservationResponse)
async def get_my_reservations(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    all: bool = Query(
        False,
        description="Admin only: list every user's reservations instead of just your own.",
    ),
    sort_by: ReservationSortField = Query(
        "created_at",
        description=(
            "Field to sort by. Defaults to created_at, today's ordering. "
            "Tiebroken by id for stable pagination."
        ),
    ),
    sort_dir: ReservationSortDir = Query(
        "desc",
        description="Sort direction. Defaults to desc (today's ordering: newest first).",
    ),
    search: ColumnText | None = Query(
        None,
        max_length=200,
        description=(
            "Case-insensitive substring match on purpose. A term of 8 or more hex "
            "digits (hyphens ignored) also matches reservations whose id starts with it."
        ),
    ),
    status_filter: list[ReservationStatus] | None = Query(
        None,
        alias="status",
        description="Only these statuses. Repeat the parameter for more than one.",
    ),
    purpose_category: str | None = Query(
        None,
        max_length=200,
        description=(
            "Only this configured purpose category, or 'none' for reservations with "
            "no category. An unknown category is a 422."
        ),
    ),
    starts_after: AwareDatetime | None = Query(
        None, description="Only reservations whose start_time is at or after this instant."
    ),
    starts_before: AwareDatetime | None = Query(
        None, description="Only reservations whose start_time is before this instant."
    ),
    ends_after: AwareDatetime | None = Query(
        None, description="Only reservations whose end_time is at or after this instant."
    ),
    ends_before: AwareDatetime | None = Query(
        None, description="Only reservations whose end_time is before this instant."
    ),
    ids: list[uuid.UUID] | None = Query(
        None,
        alias="id",
        max_length=RESERVATION_LIST_MAX_IDS,
        description=(
            "Only reservations with one of these exact ids, given as repeated id "
            "parameters (at most 100). An id with no reservation the caller may list "
            "is left out of the answer."
        ),
    ),
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    user_id = uuid.UUID(payload["sub"])
    role = payload.get("role", "user")
    # Issue #959: purpose_category is a configured string list, not an enum, so it is
    # checked here; an unknown value is a 422 (the same message the PATCH gives), never
    # a silently empty page. "none" selects rows with no category.
    if purpose_category is not None and purpose_category != PURPOSE_CATEGORY_NONE:
        try:
            validate_purpose_category(purpose_category)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
    filters = ReservationListFilters(
        search=search,
        statuses=tuple(status_filter or ()),
        purpose_category=purpose_category,
        starts_after=_as_utc(starts_after, "starts_after"),
        starts_before=_as_utc(starts_before, "starts_before"),
        ends_after=_as_utc(ends_after, "ends_after"),
        ends_before=_as_utc(ends_before, "ends_before"),
        ids=tuple(ids or ()),
    )
    # Visibility is resolved before ordering: the `all` gate below decides which
    # ROW SET the caller can see at all, and each branch's own query (the owner
    # filter in list_user_reservations, no filter in list_all_reservations) applies
    # that row set before ORDER BY / OFFSET / LIMIT ever run. A caller can therefore
    # never use sort_by/sort_dir to learn anything about a row outside that set.
    # The #959 filters are ANDed onto that same visibility-scoped query, so they too
    # can only narrow it, and `total` is the filtered total.
    if all:
        if role not in ("admin", "superadmin"):
            raise HTTPException(
                status_code=403,
                detail="Only admins can list all reservations",
            )
        reservations, total = await list_all_reservations(
            db, skip=skip, limit=limit, sort_by=sort_by, sort_dir=sort_dir, filters=filters
        )
    else:
        reservations, total = await list_user_reservations(
            db,
            user_id,
            skip=skip,
            limit=limit,
            sort_by=sort_by,
            sort_dir=sort_dir,
            filters=filters,
        )
    # The activity figures of the whole page (issue #1946, RES-ACTIVITY-11): one
    # ledger read over the page's ids, after the visibility-scoped query above chose
    # the rows, so the caller sees figures only of rows they may list. They are not a
    # sort key or a filter (RES-LIST-3).
    since, figures = await page_activity(db, reservations, now=datetime.now(timezone.utc))
    items = []
    for reservation in reservations:
        item = ReservationResponse.model_validate(reservation)
        f = figures[reservation.id]
        item.activity = ReservationActivitySummary(
            since=since,
            measured=f.window is not None,
            reserved_device_hours=f.reserved_device_hours,
            active_device_hours=f.active_device_hours,
            scope=ACTIVITY_SCOPE,
        )
        items.append(item)
    return PaginatedReservationResponse(
        items=items,
        total=total,
        skip=skip,
        limit=limit,
    )


@router.get("/calendar", response_model=list[ReservationResponse])
async def get_calendar_reservations(
    range_start: datetime = Query(...),
    range_end: datetime = Query(...),
    status: list[ReservationStatus] | None = Query(None),
    device_id: uuid.UUID | None = Query(None),
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    """Every user's reservations overlapping the window, filtered for a non-admin.

    A non-admin sees only reservations all of whose devices are visible to them.
    When that visibility cannot be answered (inventory unreachable, non-200, or a
    misshapen body) the calendar FAILS CLOSED with 503 and returns nothing (issue
    #1000, decided 2026-10-05, superseding the fail-open accepted in #131): the
    rows carry purpose, owner name, and device ids, so an unverifiable filter must
    never degrade into an unfiltered one. Admins are unfiltered and never trigger
    the lookup.

    Each bound is first converted to the UTC instant it names, a naive value taken as
    UTC (RES-CAL-4), so the span check and the query compare instants whatever offset
    the client wrote; a bound with no UTC equivalent is a 422 before any lookup.

    The only route that answers other users' reservations to a non-admin, so it
    withholds each one's `wiring_refusal` (RES-FORK-21), `device_names` (RES-VIEW-10),
    and `device_added_at` (RES-VIEW-11), through `_withhold_from_other_users`.
    """
    range_start = _as_utc(range_start, "range_start")
    range_end = _as_utc(range_end, "range_end")
    role = payload.get("role", "user")
    user_id = uuid.UUID(payload["sub"])
    visible_device_ids = None
    if role not in ("admin", "superadmin"):
        try:
            visible_device_ids = await _fetch_visible_device_ids_strict(
                user_id, credentials.credentials
            )
        except VisibleDevicesUnavailable:
            raise HTTPException(status_code=503, detail=CALENDAR_VISIBILITY_UNAVAILABLE) from None

    try:
        reservations = await list_calendar_reservations(
            db,
            range_start=range_start,
            range_end=range_end,
            status_filter=status,
            device_id=device_id,
            visible_device_ids=visible_device_ids,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return _withhold_from_other_users(
        [ReservationResponse.model_validate(r) for r in reservations],
        user_id,
        is_admin=role in ("admin", "superadmin"),
    )


def _withhold_from_other_users(
    answers: list[ReservationResponse], caller_id: uuid.UUID, *, is_admin: bool
) -> list[ReservationResponse]:
    """Take out of every answer the caller does not own, unless the caller is an admin,
    what only the owner and an admin may read: the `wiring_refusal` (RES-FORK-21), like
    the fork itself (RES-FORK-4), the stored `device_names` (RES-VIEW-10), which the
    owner could read when they booked and this caller perhaps never could, and
    `device_added_at` (RES-VIEW-11), which only live edit needs. Every other
    route that answers a reservation answers only the owner or an admin."""
    if not is_admin:
        for answer in answers:
            if answer.user_id != caller_id:
                answer.wiring_refusal = None
                answer.device_names = {}
                answer.device_added_at = {}
    return answers


def _refusal_response(exc: ValueError, status_code: int) -> JSONResponse:
    """A refused create or edit: `{"detail": <sentence>}`, plus, for a refusal that
    names things by id (`RefusalNamingIds`, issue #2152), the ids beside it."""
    beside = exc.beside if isinstance(exc, RefusalNamingIds) else {}
    return JSONResponse(status_code=status_code, content={"detail": str(exc), **beside})


def _window_conflict_response(exc: WindowConflict, *, is_admin: bool) -> JSONResponse:
    """The 409 of a window conflict on create, PATCH-add, or the PATCH extension
    (RES-CONFLICT-6, issue #1939).

    `detail` is the refusal sentence, a string byte for byte as before, because the
    frontend's `detailText`, the v1 facade, and the AI commit read it as text;
    `conflicts` beside it says, per refused device, when it is free again and the runs
    that hold it, with no holder identity for any caller. An entry has those times for an
    admin, and for a regular user when their own read of inventory answered the device;
    otherwise it is the device's id alone.
    """
    conflicts = [
        (
            ConflictingDevice(
                device_id=h.device_id,
                free_at=h.free_at,
                free_at_is_lower_bound=h.free_at_is_lower_bound,
                busy=[BusyRun(start_time=r.start_time, end_time=r.end_time) for r in h.busy],
            )
            if is_admin or str(h.device_id) in exc.answered_device_ids
            else ConflictingDeviceWithoutTimes(device_id=h.device_id)
        ).model_dump(mode="json")
        for h in exc.conflicts
    ]
    return JSONResponse(status_code=409, content={"detail": exc.detail, "conflicts": conflicts})


AVAILABILITY_VISIBILITY_UNAVAILABLE = (
    "Could not verify device visibility; availability was not checked. Retry the request."
)


@router.post(
    "/availability",
    response_model=AvailabilityResponse | AvailabilityResponseWithHolders,
)
async def get_availability(
    body: AvailabilityRequest,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    """May these devices be booked over [start_time, end_time)? (issue #1939, RES-AVAIL)

    For each device: `free`, false exactly for the devices a booking's time-conflict
    check would refuse over the window, since both read `device_holds`; that is not a
    booking's only check (RES-CREATE-11 refuses a start-now booking of a device that
    is not AVAILABLE before it), so a free device can still be refused, and a busy one
    refused first for another reason; `busy`, the runs that hold it; `free_at`, when
    the last run ends; and `free_at_is_lower_bound`, true when that run reaches the
    end of the read, so the device may stay held past `free_at`. A window longer than
    the duration cap is a 422 with create's sentence. A non-admin must see every named
    device (403 otherwise, through the strict lookup, 503 when it cannot be answered)
    and never sees who holds a run; an admin sees each run's reservation ids. Reads
    only.
    """
    user_id = uuid.UUID(payload["sub"])
    role = payload.get("role", "user")
    is_admin = role in ("admin", "superadmin")
    if not is_admin:
        try:
            visible = await _fetch_visible_device_ids_strict(user_id, credentials.credentials)
        except VisibleDevicesUnavailable:
            raise HTTPException(
                status_code=503, detail=AVAILABILITY_VISIBILITY_UNAVAILABLE
            ) from None
        if any(str(d) not in visible for d in body.device_ids):
            raise HTTPException(
                status_code=403,
                detail="You do not have access to one or more requested devices",
            )
    if body.exclude_reservation_id is not None:
        excluded = await _load_owned_or_admin(db, body.exclude_reservation_id, user_id, role)
        if excluded is None:
            raise HTTPException(status_code=404, detail="Reservation not found")
        # The read below waits on inventory: no pooled database connection is held while
        # it does.
        await db.close()
    judged = await judged_devices_or_all_exclusive(body.device_ids, credentials.credentials)
    holds = await device_holds(
        db,
        body.device_ids,
        body.start_time,
        body.end_time,
        exclusive_device_ids=judged.exclusive_device_ids,
        exclude_id=body.exclude_reservation_id,
        instance_request_ids=judged.instance_request_ids,
    )
    if is_admin:
        answer: AvailabilityResponse = AvailabilityResponseWithHolders(
            start_time=body.start_time,
            end_time=body.end_time,
            devices=[
                DeviceAvailabilityWithHolders(
                    device_id=h.device_id,
                    exclusive=h.exclusive,
                    free=h.free,
                    free_at=h.free_at,
                    free_at_is_lower_bound=h.free_at_is_lower_bound,
                    busy=[
                        BusyRunWithHolders(
                            start_time=r.start_time,
                            end_time=r.end_time,
                            reservation_ids=list(r.reservation_ids),
                        )
                        for r in h.busy
                    ],
                )
                for h in holds
            ],
        )
    else:
        answer = AvailabilityResponse(
            start_time=body.start_time,
            end_time=body.end_time,
            devices=[
                DeviceAvailability(
                    device_id=h.device_id,
                    exclusive=h.exclusive,
                    free=h.free,
                    free_at=h.free_at,
                    free_at_is_lower_bound=h.free_at_is_lower_bound,
                    busy=[BusyRun(start_time=r.start_time, end_time=r.end_time) for r in h.busy],
                )
                for h in holds
            ],
        )
    # Returned as built: the two shapes are distinct models, so a non-admin's answer
    # has no field a holder could be written into, and no union validation can pick
    # the other shape for it.
    return JSONResponse(content=answer.model_dump(mode="json"))


@router.get("/reports/utilization", response_model=UtilizationReport)
async def get_utilization_report(
    request: Request,
    start: datetime = Query(...),
    end: datetime = Query(...),
    status: list[ReservationStatus] | None = Query(None),
    include_transit: bool = Query(
        True,
        description=(
            "Fold transit gear (switches/routers on a reservation's fork "
            "wiring paths, not just its reserved devices) into by_device and "
            "by_device_purpose. False skips the cabling call entirely and "
            "reproduces phase-1, reserved-devices-only semantics."
        ),
    ),
    db: AsyncSession = Depends(get_db),
    _admin: dict = Depends(require_admin),
):
    # Issue #1523: every later read of the bounds (the day split, the run-count
    # query) sees UTC, whatever offset the caller sent; a bound with no UTC
    # equivalent is 422.
    start = _as_utc(start, "start")
    end = _as_utc(end, "end")
    status_filter = status if status else [ReservationStatus.COMPLETED]
    # The fleet section defaults to ACTIVE+COMPLETED so a reservation running
    # right now counts toward utilization; an explicit ?status= applies to
    # every section so a caller-chosen filter stays internally consistent.
    fleet_filter = status if status else FLEET_DEFAULT_STATUS_FILTER
    auth_header = request.headers.get("Authorization")
    fleet_devices = await fetch_fleet_devices(auth_header)
    try:
        report = await build_utilization_report(
            db,
            start,
            end,
            status_filter,
            fleet_status_filter=fleet_filter,
            fleet_devices=fleet_devices,
            include_transit=include_transit,
            activity_status_filter=status,
            device_names=device_names_from_fleet(fleet_devices),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except TransitGearUnavailable:
        raise HTTPException(status_code=503, detail={"error": "transit_gear_unavailable"})
    # The two run counts are asked of execution at once (OPS-REPORT-12, issue #1937).
    report.execution_run_count, report.health_poll_run_count = await asyncio.gather(
        fetch_execution_run_count(start, end, auth_header),
        fetch_health_poll_run_count(start, end, auth_header),
    )
    await _roll_up_groups(report, auth_header)
    return report


async def _roll_up_groups(report: UtilizationReport, auth_header: str | None) -> None:
    """Fill the hours section's and the activity section's group rows from ONE group
    lookup over the users of both (OPS-REPORT-5, OPS-REPORT-20), failing soft the same
    way: a user auth cannot place is Ungrouped."""
    activity_users = [row.id for row in report.activity.by_user] if report.activity else []
    user_ids = list(dict.fromkeys([b.user_id for b in report.by_user] + activity_users))
    user_groups = await fetch_user_groups_map(user_ids, auth_header)
    report.by_group = rollup_by_group(report.by_user, user_groups)
    if report.activity is not None:
        report.activity.by_group = rollup_activity_by_group(report.activity.by_user, user_groups)


@router.get("/reports/utilization.csv")
async def get_utilization_report_csv(
    request: Request,
    start: datetime = Query(...),
    end: datetime = Query(...),
    section: str = Query(
        "user",
        pattern=(
            "^(user|device|fleet|purpose|user_purpose|device_purpose|purpose_suggested|activity)$"
        ),
    ),
    status: list[ReservationStatus] | None = Query(None),
    include_transit: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    _admin: dict = Depends(require_admin),
):
    # Issue #1523: the file name below is dated with the bounds' UTC dates, the
    # same calendar the day section uses; a bound with no UTC equivalent is 422.
    start = _as_utc(start, "start")
    end = _as_utc(end, "end")
    status_filter = status if status else [ReservationStatus.COMPLETED]
    auth_header = request.headers.get("Authorization")
    fleet_devices = None
    fleet_filter = None
    device_names = None
    if section == "fleet":
        # Only the fleet section needs the inventory join; skip the HTTP
        # round-trip for the other sections.
        fleet_filter = status if status else FLEET_DEFAULT_STATUS_FILTER
        fleet_devices = await fetch_fleet_devices(auth_header)
        if fleet_devices is None:
            raise HTTPException(status_code=503, detail="Inventory service is unreachable")
    elif section in ("activity", "device", "device_purpose"):
        # The sections with device rows name them from inventory and fail soft: when it
        # cannot answer, a row takes the name the reservations kept (OPS-REPORT-14).
        device_names = device_names_from_fleet(await fetch_fleet_devices(auth_header))
    try:
        report = await build_utilization_report(
            db,
            start,
            end,
            status_filter,
            fleet_status_filter=fleet_filter,
            fleet_devices=fleet_devices,
            include_transit=include_transit,
            activity_status_filter=status,
            device_names=device_names,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except TransitGearUnavailable:
        raise HTTPException(status_code=503, detail={"error": "transit_gear_unavailable"})
    if section == "activity":
        await _roll_up_groups(report, auth_header)
    body = report_to_csv(report, section)
    filename = f"utilization-{section}-{start.date().isoformat()}-to-{end.date().isoformat()}.csv"
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/purpose-categories", response_model=PurposeCategoriesResponse)
async def get_purpose_categories(
    _payload: dict = Depends(get_current_user_payload),
):
    """The configured lab purpose taxonomy, in order (issue #646 phase 1).

    Any authenticated user; registered ahead of GET /{reservation_id} so
    "purpose-categories" is never swallowed by that path parameter.
    """
    return PurposeCategoriesResponse(categories=list(settings.purpose_categories))


@router.get("/internal/active", response_model=OwnsActiveResponse)
async def owns_active_reservation_for_device(
    user_id: uuid.UUID = Query(...),
    device_id: uuid.UUID = Query(...),
    x_internal_token: str = Header(...),
    db: AsyncSession = Depends(get_db),
):
    """Does this user own an ACTIVE reservation containing this device?

    Internal-token-guarded service-to-service endpoint. Used by inventory's
    widened ACL helper so a reservation owner without an explicit `manage`
    grant on a device can still author and schedule configs against devices
    in their own currently-active reservation. Returns owns_active=False on
    any failure or absence; closed-by-default.

    Device membership is an indexed EXISTS over reservation_devices; the
    time-window check stays in Python so naive timestamps from the SQLite
    test backend are normalized to UTC consistently with Postgres.
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")

    now = datetime.now(timezone.utc)
    result = await db.execute(
        select(Reservation).where(
            Reservation.user_id == user_id,
            Reservation.status == ReservationStatus.ACTIVE,
            exists().where(
                and_(
                    ReservationDevice.reservation_id == Reservation.id,
                    ReservationDevice.device_id == device_id,
                )
            ),
        )
    )
    for reservation in result.scalars():
        start = reservation.start_time
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        end = reservation.end_time
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        if start <= now <= end:
            return OwnsActiveResponse(owns_active=True)
    return OwnsActiveResponse(owns_active=False)


@router.get("/internal/held-devices", response_model=HeldDevicesResponse)
async def list_devices_held_by_user(
    user_id: uuid.UUID = Query(...),
    x_internal_token: str = Header(...),
    db: AsyncSession = Depends(get_db),
) -> HeldDevicesResponse:
    """Return every device the user's live reservations hold (issue #1030).

    Internal-token-guarded service-to-service endpoint. Live means
    PENDING_PROVISION or ACTIVE, the statuses that hold devices under the hold
    rule; a PENDING row holds nothing and a terminal row has let go. Inventory
    reads this to grant a non-admin owner visibility of the instance device that
    represents their dynamic instance, which joins the "No Pool" group and is
    otherwise outside their device-group visibility. Inventory intersects the
    answer with instance devices, so listing physical devices here grants
    nothing. Declared before /internal/{reservation_id} so the literal segment
    is not parsed as a reservation id.
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    result = await db.execute(
        select(ReservationDevice.device_id)
        .join(Reservation, Reservation.id == ReservationDevice.reservation_id)
        .where(
            Reservation.user_id == user_id,
            Reservation.status.in_((ReservationStatus.PENDING_PROVISION, ReservationStatus.ACTIVE)),
        )
        .distinct()
    )
    return HeldDevicesResponse(device_ids=sorted({row[0] for row in result.all()}, key=str))


@router.get("/internal/active-users", response_model=list[uuid.UUID])
async def list_active_reservation_users_for_device(
    device_id: uuid.UUID = Query(...),
    x_internal_token: str = Header(...),
    db: AsyncSession = Depends(get_db),
) -> list[uuid.UUID]:
    """Return user_ids of every active reservation that includes this device.

    Used by notifications (ROADMAP #13 iter 2) to fan out device health
    transition events to anyone currently using the device. Device membership
    is an indexed EXISTS over reservation_devices; the time-window check stays
    in Python so naive SQLite timestamps normalize to UTC consistently.

    Deduplicates: a user with multiple active reservations on the same
    device appears once.
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")

    now = datetime.now(timezone.utc)
    result = await db.execute(
        select(Reservation).where(
            Reservation.status == ReservationStatus.ACTIVE,
            exists().where(
                and_(
                    ReservationDevice.reservation_id == Reservation.id,
                    ReservationDevice.device_id == device_id,
                )
            ),
        )
    )
    user_ids: set[uuid.UUID] = set()
    for reservation in result.scalars():
        start = reservation.start_time
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        end = reservation.end_time
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        if start <= now <= end:
            user_ids.add(reservation.user_id)
    return list(user_ids)


@router.get("/internal/by-topology/{topology_id}")
async def list_reservations_for_topology(
    topology_id: uuid.UUID,
    x_internal_token: str = Header(...),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """Return reservations referencing a topology, unfiltered by device visibility.

    Internal-token-guarded service-to-service endpoint used by the cabling
    service's reservation lock. The user-facing /calendar route is visibility-
    filtered for non-admins, so a non-admin topology creator cannot see (and
    would not be blocked by) a reservation held by another user on devices they
    cannot see. This endpoint sees every reservation on the topology so the lock
    holds across visibility boundaries. Declared before /internal/{reservation_id}
    so the literal "by-topology" segment is not parsed as a reservation id.
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    result = await db.execute(select(Reservation).where(Reservation.topology_id == topology_id))
    return [
        {
            "id": str(r.id),
            "user_id": str(r.user_id),
            "topology_id": str(r.topology_id) if r.topology_id else None,
            "status": r.status.value,
            "end_time": r.end_time.isoformat(),
        }
        for r in result.scalars()
    ]


@router.get("/internal/by-device/{device_id}")
async def list_reservations_for_device(
    device_id: uuid.UUID,
    x_internal_token: str = Header(...),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """Return reservations containing this device, unfiltered by visibility.

    Internal-token-guarded service-to-service endpoint. Issue #337: inventory's
    config-version restore needed the device-scoped equivalent of
    /internal/by-topology, which cabling's reservation lock uses for topology
    restore. This sees every reservation on the device regardless of who holds
    it, so the guard cannot be fooled by device-group visibility the way the
    user-facing /calendar route is. Device membership is an indexed EXISTS over
    reservation_devices, matching /internal/active and /internal/active-users.
    Declared before /internal/{reservation_id} so the literal "by-device"
    segment is not parsed as a reservation id.
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    result = await db.execute(
        select(Reservation).where(
            exists().where(
                and_(
                    ReservationDevice.reservation_id == Reservation.id,
                    ReservationDevice.device_id == device_id,
                )
            )
        )
    )
    return [
        {
            "id": str(r.id),
            "user_id": str(r.user_id),
            "device_id": str(device_id),
            "status": r.status.value,
            "end_time": r.end_time.isoformat(),
        }
        for r in result.scalars()
    ]


@router.post(NAMES_PATH, response_model=list[ReservationName])
async def list_reservation_names(
    body: ReservationNamesRequest,
    x_internal_token: str = Header(...),
    db: AsyncSession = Depends(get_db),
) -> list[ReservationName]:
    """What names each of these reservations: its purpose and its owner (issue #2153).

    Internal-token-guarded service-to-service endpoint, unfiltered: notifications names
    a reservation to its own owner, and inventory and cabling name the reservations
    that block a refused delete, restore, or topology save, each only where the caller
    may see it (`herd_common.reservation_names.may_see_reservation`), which is what
    `user_id` and `device_ids` are for. The purpose is one line of at most PURPOSE_NAME_MAX_LENGTH
    characters. An id with no reservation is left out.
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    found = await reservations_by_ids(db, set(body.reservation_ids))
    return [
        ReservationName(
            id=r.id,
            user_id=r.user_id,
            owner_name=r.owner_name or "",
            purpose=r.purpose,
            device_ids=list(r.device_ids),
        )
        for r in found.values()
    ]


@router.get("/internal/{reservation_id}", response_model=ReservationInternalStatus)
async def get_reservation_internal_status(
    reservation_id: uuid.UUID,
    x_internal_token: str = Header(...),
    db: AsyncSession = Depends(get_db),
):
    """Internal status lookup for service-to-service callers (e.g., apply scheduler).

    Guarded by X-Internal-Token. Returns status + is_active boolean (status ACTIVE
    AND within window) so callers do not need to replicate active-window logic.
    Also reports whether purpose classification is still owed
    (purpose_classification_pending, issue #1039): the purpose sweep will still
    select the row, so false once its attempts reach the cap (issue #1067).
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    reservation = await db.get(Reservation, reservation_id)
    if not reservation:
        raise HTTPException(status_code=404, detail="Reservation not found")
    # SQLite (test backend) drops tzinfo; Postgres preserves it. Treat naive as UTC.
    start = reservation.start_time
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    end = reservation.end_time
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    is_active = reservation.status == ReservationStatus.ACTIVE and start <= now <= end
    return ReservationInternalStatus(
        id=reservation.id,
        status=reservation.status,
        is_active=is_active,
        start_time=start,
        end_time=end,
        # The sweep's own selection (_run_purpose_classify_reconcile): requested, no
        # suggestion, and attempts below the cap. A capped row is never selected
        # again, so it is not pending (issue #1067); the admin backfill resets its
        # attempts and makes it pending again.
        purpose_classification_pending=(
            reservation.purpose_classify_requested_at is not None
            and reservation.purpose_suggestion is None
            and (reservation.purpose_classify_attempts or 0)
            < settings.purpose_classify_max_attempts
        ),
    )


@router.post("/internal/{reservation_id}/provision-result", response_model=ProvisionResultResponse)
async def post_provision_result(
    reservation_id: uuid.UUID,
    body: ProvisionResultRequest,
    x_internal_token: str = Header(...),
    db: AsyncSession = Depends(get_db),
):
    """Provision-result callback from the execution service (ADR 0004, issue #32).

    Guarded by X-Internal-Token. Idempotent per reservation: only a reservation
    still in PENDING_PROVISION transitions (success activates and stages
    reservation.created; failure lands FAILED and stages reservation.failed). A
    duplicate or late callback returns 200 with applied=False and never
    resurrects a reservation the timeout backstop or a user cancel already
    moved on.
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    reservation, applied = await apply_provision_result(
        db,
        reservation_id,
        succeeded=body.succeeded,
        device_ids=body.device_ids,
        error=body.error,
    )
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found")
    return ProvisionResultResponse(
        reservation_id=reservation.id,
        status=reservation.status,
        applied=applied,
    )


@router.get("/{reservation_id}", response_model=ReservationResponse)
async def get_reservation_by_id(
    reservation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    user_id = uuid.UUID(payload["sub"])
    reservation = await get_reservation(db, reservation_id, user_id)
    if not reservation:
        raise HTTPException(status_code=404, detail="Reservation not found")
    return reservation


@router.patch("/{reservation_id}", response_model=ReservationResponse)
async def update_reservation_by_id(
    reservation_id: uuid.UUID,
    body: ReservationUpdate,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    """Update a reservation (end_time, purpose, device_ids). The owner, or an admin
    or superadmin on any owner's reservation (issue #2164, RES-PATCH-2); ACTIVE or
    PENDING only. Only a device the edit adds must be visible to a regular user: 403
    for one that is not; a device already on the reservation may stay or leave
    whatever they can see now (issue #2281). An admin's add to another user's
    reservation is judged against the owner's visibility: 403 for a device the owner
    cannot see, 503 when that cannot be read (RES-PATCH-7)."""
    user_id = uuid.UUID(payload["sub"])
    role = payload.get("role", "user")

    token = credentials.credentials

    try:
        reservation = await update_reservation(
            db,
            reservation_id,
            user_id,
            body,
            token=token,
            is_admin=_is_admin_role(role),
            owner_visible_device_ids=_owner_visible_device_ids_reader(token),
            # A regular user adds only devices they can see; an admin sees every one.
            caller_visible_device_ids=(
                None if _is_admin_role(role) else lambda: _fetch_visible_device_ids(user_id, token)
            ),
        )
    except AddedDevicesNotVisible:
        raise HTTPException(
            status_code=403, detail="You do not have access to one or more requested devices"
        ) from None
    except AddedDevicesNotVisibleToOwner:
        raise HTTPException(status_code=403, detail=OWNER_CANNOT_SEE_ADDED_DEVICES) from None
    except OwnerVisibilityUnavailable:
        raise HTTPException(status_code=503, detail=OWNER_VISIBILITY_UNAVAILABLE) from None
    except TopologyDeviceNotMember as exc:
        raise HTTPException(
            status_code=400,
            detail={"error": "topology_device_not_member", "device_ids": exc.device_ids},
        )
    except ValueError as exc:
        return _refusal_response(exc, 400)
    except WindowConflict as exc:
        return _window_conflict_response(exc, is_admin=_is_admin_role(role))
    except LookupError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=unavailable_detail(exc))
    if not reservation:
        raise HTTPException(status_code=404, detail="Reservation not found")
    return reservation


@router.get(
    "/{reservation_id}/owner-device-access",
    response_model=OwnerDeviceAccessResponse,
    response_model_exclude_none=True,
)
async def get_owner_device_access(
    reservation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    """Which devices this caller may add to the reservation for its owner (issue #2169,
    RES-PATCH-16), so the page marks exactly what the save would refuse.

    The owner or any admin (`_load_owned_or_admin`), in every status; anyone else, and
    an unknown id, gets 404 before any other service is asked. The answer is the judge's
    own (`owner_device_access`, RES-PATCH-7): `judged` false, with nothing else, for the
    caller's own reservation and for an owner who is an active admin or superadmin;
    otherwise `judged` true with the owner's visible device ids, which an admin may
    already read from inventory's `GET /device-groups/visible-devices` for any user. 503
    when the owner's role or visibility cannot be read.
    """
    user_id = uuid.UUID(payload["sub"])
    role = payload.get("role", "user")
    reservation = await _load_owned_or_admin(db, reservation_id, user_id, role)
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found")
    # The reads below may wait on auth and inventory: no pooled database connection is
    # held while they do (as the cable peer names).
    await db.close()
    try:
        visible = await owner_device_access(
            reservation, user_id, _owner_visible_device_ids_reader(credentials.credentials)
        )
    except OwnerVisibilityUnavailable:
        raise HTTPException(status_code=503, detail=OWNER_VISIBILITY_UNAVAILABLE) from None
    if visible is None:
        return OwnerDeviceAccessResponse(judged=False)
    return OwnerDeviceAccessResponse(judged=True, device_ids=sorted(visible))


@router.delete("/{reservation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_reservation_by_id(
    reservation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    user_id = uuid.UUID(payload["sub"])
    role = payload.get("role", "user")
    # Admins may cancel any reservation (issue #340); the service records the
    # acting admin in cancelled_by when this is a cross-owner override. A
    # non-admin still only reaches their own reservations (404 otherwise).
    reservation = await cancel_reservation(
        db,
        reservation_id,
        user_id,
        token=credentials.credentials,
        is_admin=_is_admin_role(role),
    )
    if not reservation:
        raise HTTPException(status_code=404, detail="Reservation not found")


@router.put("/{reservation_id}/release", response_model=ReservationResponse)
async def release_reservation_early(
    reservation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    """End an ACTIVE reservation early. The owner, or an admin or superadmin on any
    owner's reservation (issue #2164, RES-RELEASE-1); anyone else gets 404."""
    user_id = uuid.UUID(payload["sub"])
    role = payload.get("role", "user")
    reservation = await release_reservation(
        db,
        reservation_id,
        user_id,
        token=credentials.credentials,
        is_admin=_is_admin_role(role),
    )
    if not reservation:
        raise HTTPException(status_code=404, detail="Reservation not found")
    return reservation


@router.patch("/{reservation_id}/purpose-category", response_model=ReservationResponse)
async def set_reservation_purpose_category(
    reservation_id: uuid.UUID,
    body: PurposeCategoryUpdate,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    """Set or clear a reservation's lab purpose classification (issue #646 phase 1).

    Owner or admin, allowed in any status including terminal. A null body
    clears the classification and its set_by/set_at together.
    """
    user_id = uuid.UUID(payload["sub"])
    role = payload.get("role", "user")
    try:
        reservation, forbidden = await set_purpose_category(
            db, reservation_id, user_id, role, body.purpose_category
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found")
    if forbidden:
        raise HTTPException(
            status_code=403,
            detail="Only the reservation owner or an admin may set its purpose category",
        )
    return reservation


@router.put("/{reservation_id}/long-running", response_model=ReservationResponse)
async def declare_reservation_long_running(
    reservation_id: uuid.UUID,
    body: LongRunningDeclaration,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    """Declare, or re-declare, that the reservation runs a long unattended test
    (issue #1943, RES-LONGRUN-1 to RES-LONGRUN-4). Owner only, every role: anyone
    else, an admin included, gets the 404 an unknown id gets. PENDING or ACTIVE only
    (409 otherwise)."""
    user_id = uuid.UUID(payload["sub"])
    try:
        reservation = await declare_long_running(db, reservation_id, user_id, body.note)
    except LongRunningStatusRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found")
    return reservation


@router.delete("/{reservation_id}/long-running", response_model=ReservationResponse)
async def clear_reservation_long_running(
    reservation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    """Clear the long-running declaration (issue #1943, RES-LONGRUN-5): the same
    owner and status rules as the declaration; clearing an undeclared reservation
    answers 200 and changes nothing."""
    user_id = uuid.UUID(payload["sub"])
    try:
        reservation = await clear_long_running(db, reservation_id, user_id)
    except LongRunningStatusRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found")
    return reservation


@router.get("/{reservation_id}/activity", response_model=ReservationActivity)
async def get_reservation_activity(
    reservation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    """Reserved and active device-hours through HERD for one reservation (issue
    #1944, RES-ACTIVITY-7, RES-ACTIVITY-8). The owner or any admin, as the fork
    routes (`_load_owned_or_admin`); anyone else, and an unknown id, gets 404
    `Reservation not found`."""
    user_id = uuid.UUID(payload["sub"])
    role = payload.get("role", "user")
    reservation = await _load_owned_or_admin(db, reservation_id, user_id, role)
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found")
    since, figures = await reservation_activity(db, reservation, now=datetime.now(timezone.utc))
    window = figures.window
    declared = reservation.long_running_declared_at
    return ReservationActivity(
        reservation_id=reservation.id,
        since=since,
        measured=window is not None,
        window_start=window.start if window is not None else None,
        window_end=window.end if window is not None else None,
        reserved_device_hours=figures.reserved_device_hours,
        active_device_hours=figures.active_device_hours,
        devices=[
            {
                "device_id": d.device_id,
                "reserved_hours": d.reserved_hours,
                "active_hours": d.active_hours,
                "last_activity_at": d.last_activity_at,
            }
            for d in figures.devices
        ],
        long_running_declared_at=None if declared is None else to_utc_instant(declared),
        long_running_note=reservation.long_running_note,
        scope=ACTIVITY_SCOPE,
    )


# Pinned 409 wordings when a fork mutation targets a non-ACTIVE reservation. A fork
# is editable only while its reservation is live; after it ends the fork is the frozen
# as-built record (ADR 0006 Decision 5).
FORK_EDIT_REQUIRES_ACTIVE = "Fork editing requires an ACTIVE reservation"
FORK_SAVE_REQUIRES_ACTIVE = "Fork save requires an ACTIVE reservation"

# Issue #622: the restore endpoint's contract pins a structured 409 body rather than
# the plain-string wording the two guards above use, since the frontend history panel
# branches on `error` rather than matching the message text.
FORK_RESTORE_REQUIRES_ACTIVE = {"error": "reservation_not_active"}

# Pinned 409 wording when a wiring retry targets a not-yet-provisioned reservation.
# ADR 0009 phase 3 (issue #369) relaxed the old ACTIVE-only rule: retry is permitted for
# ACTIVE and the terminal statuses (COMPLETED/CANCELLED/FAILED), because a stuck
# release-direction disconnect must be able to finish after a reservation ends (the
# execution side scopes the freeze to build-direction rows). Only PENDING and
# PENDING_PROVISION are refused: there is no provisioned wiring to reattempt yet.
WIRING_RETRY_NOT_PROVISIONED = "Wiring retry requires a provisioned reservation"

# Reservation statuses whose wiring may be reattempted (everything but the two
# pre-provision states).
_WIRING_RETRY_ALLOWED_STATUSES = frozenset(
    {
        ReservationStatus.ACTIVE,
        ReservationStatus.COMPLETED,
        ReservationStatus.CANCELLED,
        ReservationStatus.FAILED,
    }
)


class ForkWriteBody(BaseModel):
    """What a draft, a save, and a restore may say of the canvas they write. It is passed on
    to cabling and read by nothing here.

    `write_order` is the place of this canvas among those one page session sends
    (TOPO-ORDER-1); without it the canvas is stored as the last writer's. `made_from` is the
    version it was made from (TOPO-ORDER-4); a save without it is never refused for a newer
    version, so it can release what another editor committed.
    """

    write_order: WriteOrder | None = None
    made_from: CanvasOrigin | None = None

    def as_fields(self) -> dict:
        return self.model_dump(mode="json", include={"write_order", "made_from"}, exclude_none=True)


class ForkCanvasBody(ForkWriteBody):
    """Body for PUT /{id}/fork/canvas: the loose draft canvas (matches cabling)."""

    canvas_data: dict[str, Any]


class ForkSaveBody(ForkWriteBody):
    """Body for POST /{id}/fork/save: the canvas to reconcile (matches cabling).

    created_by is not accepted from the client; reservations stamps it with the
    authenticated user before forwarding, so save provenance cannot be spoofed.
    """

    canvas_data: dict[str, Any]


class ForkRestoreBody(ForkWriteBody):
    """Optional body for POST /{id}/fork/versions/{version_id}/restore."""


async def _load_owned_or_admin(
    db: AsyncSession, reservation_id: uuid.UUID, user_id: uuid.UUID, role: str
) -> Reservation | None:
    """Load a reservation for its owner, or for an admin over any owner.

    The routes' spelling of the ONE owner-or-admin loader,
    `get_reservation_owned_or_admin` (issue #2164), which the edit, release, and
    cancel paths in the service call too: a non-admin who is not the owner misses
    the owner-filtered load and gets None (the router maps that to 404, never a 403
    that would leak the reservation's existence).
    """
    return await get_reservation_owned_or_admin(
        db, reservation_id, user_id, is_admin=_is_admin_role(role)
    )


def _is_admin_role(role: str | None) -> bool:
    """Whether a JWT role may act on another user's reservation (issue #2164)."""
    return role in ("admin", "superadmin")


CABLING_UNAVAILABLE = "Cabling service is unavailable"
EXECUTION_UNAVAILABLE = "Execution service is unavailable"
# The fixed detail of a relayed 4xx whose body is not JSON (RES-FORK-10, RES-FORK-18).
CABLING_REQUEST_FAILED = "Cabling request failed"
EXECUTION_REQUEST_FAILED = "Execution request failed"

# Issue #1577: cabling answered a save with 2xx, so the save most likely committed,
# but its answer could not be read. Not "the save failed": the sweep's wiring heal
# (RES-FORK-13) stages what the save changed.
FORK_SAVE_ANSWER_UNREADABLE = (
    "Cabling answered the save, but its answer could not be read; "
    "reload the fork to see whether the save was applied"
)


# How deep a relayed cabling 2xx may nest (issue #2033): a fork or version answer holds
# the canvas one level down, and cabling accepts and answers a canvas nested 64 levels
# (its `MAX_CANVAS_DEPTH`, TOPO-SHAPE-2), so an honest answer nests up to 65, past the
# shared `JSON_OBJECT_MAX_DEPTH`. tests/unit/test_fork_relay_depth.py fails when the two
# drift apart. Execution's wiring answers nest three levels and take the shared bound.
FORK_ANSWER_MAX_DEPTH = 65


def _relay_success_body(resp: httpx.Response, *, unreadable_detail: str, max_depth: int) -> Any:
    """The JSON of a relayed 2xx, or 503 `unreadable_detail` when it does not parse
    (issue #1577) or nests deeper than `max_depth` levels (issue #2033). Any other JSON
    value passes through unchanged: the proxy routes declare no response model, so
    FastAPI's encoder walks the value in Python frames, and one it cannot walk would
    answer 500."""
    if resp.status_code == 204 or not resp.content:
        return None
    try:
        return read_relayed_body(resp, max_depth=max_depth)
    except UpstreamBodyUnusable as exc:
        logger.warning(
            "A relayed 2xx answer could not be read (%s)",
            exc.reason,
            extra={"action": "relayed_answer_unusable", "reason": exc.reason},
        )
        raise HTTPException(status_code=503, detail=unreadable_detail) from None


async def _cabling_canvas_write(
    method: str,
    path: str,
    json_body: dict,
    *,
    body: ForkWriteBody | None,
    apply_within: float,
) -> httpx.Response:
    """Forward one write of a fork's canvas, THE way a draft, a save, and a restore reach
    cabling (issue #2425, RES-FORK-26).

    It carries what the caller said of the canvas (`ForkWriteBody`) and `apply_by`, the moment
    its commit must start by, and this service waits `FORK_WRITE_MARGIN_SECONDS` longer
    than that. So a write that is answered here as failed for running out of time is not
    stored afterwards, unless its commit, or a difference between the two services'
    clocks, uses up that margin.
    """
    apply_by = datetime.now(timezone.utc) + timedelta(seconds=apply_within)
    limits = {"apply_by": apply_by.isoformat(), **(body.as_fields() if body else {})}
    return await _cabling_fork_call(
        method,
        path,
        json_body={**json_body, **limits},
        timeout=apply_within + FORK_WRITE_MARGIN_SECONDS,
    )


def _is_expired_write(detail: Any) -> bool:
    return isinstance(detail, dict) and detail.get("error") == FORK_WRITE_EXPIRED_ERROR


def _relay_cabling_fork_response(
    resp: httpx.Response, *, unreadable_detail: str = CABLING_UNAVAILABLE
) -> Any:
    """Return a cabling fork response's JSON, or raise the mapped user-facing error.

    5xx maps to 503 (the issue #131 upstream-error convention; a transport failure
    is raised as RuntimeError upstream and mapped to 503 by the same rule). A 4xx
    keeps its status and relays its JSON detail, so cabling's structured 409 detail
    (port conflicts, ARCHIVED refusal) reaches the user unchanged; a 4xx body that is
    not JSON answers the fixed `CABLING_REQUEST_FAILED`, never its text.

    R4 review fix on 2ade362c: a 5xx body that IS structured JSON (e.g. cabling's
    L3 gate 503 ``{"error": "l3_config_unavailable"}``) relays that structured
    detail instead of the generic message, so the client can distinguish "cabling
    is down" from "cabling is up but can't verify routing intent right now"; the
    generic "Cabling service is unavailable" is kept ONLY when the 5xx body is not
    valid JSON at all (a raw proxy error page, an empty body, or one nested deeper
    than the decoder's recursion limit, issue #1577).

    A 2xx whose body does not parse (issue #1577), or nests deeper than
    `FORK_ANSWER_MAX_DEPTH` levels (issue #2033), answers 503 `unreadable_detail`;
    the save route passes its own wording, since its save most likely committed.

    Cabling's 409 for a canvas write past its `apply_by` becomes a 503 with the same detail
    (RES-FORK-26): the caller asked for nothing wrong, and may ask again.
    """
    if resp.status_code >= 500:
        detail = _cabling_detail(resp, fallback=None)
        raise HTTPException(
            status_code=503,
            detail=detail if detail is not None else CABLING_UNAVAILABLE,
        )
    if resp.status_code >= 400:
        detail = _cabling_detail(resp, fallback=CABLING_REQUEST_FAILED)
        raise HTTPException(
            status_code=503 if _is_expired_write(detail) else resp.status_code,
            detail=detail,
        )
    return _relay_success_body(
        resp, unreadable_detail=unreadable_detail, max_depth=FORK_ANSWER_MAX_DEPTH
    )


def _relay_execution_response(resp: httpx.Response) -> Any:
    """Return an execution wiring response's JSON, or raise the mapped user error.

    Same discipline as _relay_cabling_fork_response (ADR 0007 Decision 6): 5xx maps to
    503; a 4xx (execution's 409 frozen refusal, its 503-mapped upstream) keeps its
    status and relays its JSON detail, so the structured detail reaches the user
    unchanged; a 4xx body that is not JSON answers the fixed `EXECUTION_REQUEST_FAILED`,
    never its text. A 2xx whose body does not parse (issue #1577), or nests deeper than
    `JSON_OBJECT_MAX_DEPTH` levels (issue #2033), answers 503 `Execution service is
    unavailable`.
    """
    if resp.status_code >= 500:
        raise HTTPException(status_code=503, detail=EXECUTION_UNAVAILABLE)
    if resp.status_code >= 400:
        raise HTTPException(
            status_code=resp.status_code,
            detail=_cabling_detail(resp, fallback=EXECUTION_REQUEST_FAILED),
        )
    return _relay_success_body(
        resp, unreadable_detail=EXECUTION_UNAVAILABLE, max_depth=JSON_OBJECT_MAX_DEPTH
    )


def _cabling_detail(resp: httpx.Response, *, fallback: Any = CABLING_REQUEST_FAILED) -> Any:
    """Extract cabling's error detail, unwrapping the FastAPI {"detail": ...}
    envelope. Returns ``fallback`` when the body is not valid JSON at all (S10
    review fix, round 2: folds the former ``_cabling_json_detail_or_none`` into
    this one function via the flag, one unwrapper instead of two nearly
    -identical ones). The 4xx relays pass their fixed wording
    (``CABLING_REQUEST_FAILED``, ``EXECUTION_REQUEST_FAILED``) for a non-JSON 4xx
    body; the 5xx relay passes
    ``fallback=None`` so it can keep its own generic "Cabling service is
    unavailable" message instead of surfacing a raw proxy error page as if it
    were a structured detail. A body nested deeper than `JSON_OBJECT_MAX_DEPTH` levels
    is "not valid JSON" here too (issues #1577 and #2033).
    """
    try:
        body = read_relayed_body(resp)
    except UpstreamBodyUnusable:
        return fallback
    if isinstance(body, dict) and "detail" in body:
        return body["detail"]
    return body


@router.get("/{reservation_id}/fork")
async def get_reservation_fork(
    reservation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    """Return the reservation's editable/as-built fork (ADR 0006 Decision 2).

    Owner-or-admin gated. Allowed for ANY reservation status: reading the as-built
    record after the reservation ends is the point. Forwards to cabling's internal
    fork GET. On a cabling 404 the behavior forks on status: an ACTIVE reservation
    lazy-creates the fork through the idempotent POST /internal/forks (ADR 0001
    Decision 3 Case A, including a reservation with no parent topology) and re-reads;
    a non-ACTIVE reservation with no fork returns 404. The relayed body carries
    draft_restored_from_id (issue #622) whenever the draft was last restored from an
    earlier version and not yet saved, so the frontend can label it "restored from
    version N, unsaved".

    Issue #1008: both reads forward the caller's own bearer to cabling
    (``on_behalf_of``), so a non-admin owner's wiring comes back with every hop end
    on a device outside their visibility redacted, and cabling's 503 when it cannot
    verify visibility relays as a 503. The lazy-create POST stays a plain service
    call.
    """
    on_behalf_of = f"Bearer {credentials.credentials}"
    user_id = uuid.UUID(payload["sub"])
    role = payload.get("role", "user")
    reservation = await _load_owned_or_admin(db, reservation_id, user_id, role)
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found")

    try:
        resp = await _cabling_fork_call(
            "GET", f"/internal/forks/{reservation_id}", on_behalf_of=on_behalf_of
        )
        if resp.status_code == 404:
            if reservation.status != ReservationStatus.ACTIVE:
                raise HTTPException(status_code=404, detail="Fork not found")
            # Case A lazy-create: build the bench on first read of a live reservation,
            # even with no parent topology, then re-read. The create reads the device set
            # and stores its outcome in sessions of its own (issue #2013).
            await _end_read_transaction(db)
            await _lazy_create_reservation_fork(
                reservation_id, reservation.topology_id, str(reservation.user_id)
            )
            resp = await _cabling_fork_call(
                "GET", f"/internal/forks/{reservation_id}", on_behalf_of=on_behalf_of
            )
        elif await _instances_now_drawn(db, reservation, resp):
            resp = await _cabling_fork_call(
                "GET", f"/internal/forks/{reservation_id}", on_behalf_of=on_behalf_of
            )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=unavailable_detail(exc))
    return _relay_cabling_fork_response(resp)


def _devices_drawn(read: httpx.Response) -> list[uuid.UUID]:
    """The devices the canvas of a fork read draws; none for an answer that is no fork,
    which the relay refuses."""
    try:
        return fork_canvas_device_ids(read_json_body(read, expect=dict).get("canvas_data"))
    except UpstreamBodyUnusable:
        return []


async def _instances_now_drawn(
    db: AsyncSession, reservation: Reservation, read: httpx.Response
) -> bool:
    """Have the instances of a live reservation drawn in the fork `read` answered, when
    cabling was not told of them yet: a fork made before they were drawn (RES-FORK-29).
    False when nothing was owed or it could not be done, and `read` is the answer then."""
    live = reservation.status == ReservationStatus.ACTIVE
    if read.status_code >= 400 or not live or not reservation.dynamic_requests:
        return False
    if instances_drawn(reservation, _devices_drawn(read)):
        return False
    asked = (reservation.id, reservation.topology_id, str(reservation.user_id))
    await _end_read_transaction(db)
    try:
        await _lazy_create_reservation_fork(*asked)
    except RuntimeError as exc:
        logger.warning(
            "The instances of reservation %s could not be drawn in its topology",
            asked[0],
            extra={"action": "fork_instances_not_drawn", "reason": failure_label(exc)},
        )
        return False
    return True


@router.put("/{reservation_id}/fork/canvas")
# A canvas: a large JSON body (issue #1484).
@extends_body_limit(lambda: LARGE_JSON_BODY_BYTES)
async def update_reservation_fork_canvas(
    reservation_id: uuid.UUID,
    body: ForkCanvasBody,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    """Loose-draft edit of the reservation's fork canvas (ADR 0006 Decision 2).

    Owner-or-admin gated and ACTIVE-only: a fork is editable only while its
    reservation is live (409 otherwise). An admin's draft of another user's
    reservation that names a device not already on it is judged for the OWNER, the
    PATCH's rule (`judge_fork_canvas_devices_for_owner`, RES-FORK-4): 403 for a
    device the owner cannot see, 503 when that cannot be read, and cabling is not
    called. Forwards the canvas to cabling's loose PUT, which stores without
    reconcile. A cabling 409 (ARCHIVED fork) relays verbatim.
    """
    user_id = uuid.UUID(payload["sub"])
    role = payload.get("role", "user")
    reservation = await _load_owned_or_admin(db, reservation_id, user_id, role)
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found")
    if reservation.status != ReservationStatus.ACTIVE:
        raise HTTPException(status_code=409, detail=FORK_EDIT_REQUIRES_ACTIVE)
    try:
        await judge_fork_canvas_devices_for_owner(
            reservation,
            user_id,
            body.canvas_data,
            _owner_visible_device_ids_reader(credentials.credentials),
        )
    except AddedDevicesNotVisibleToOwner:
        raise HTTPException(status_code=403, detail=OWNER_CANNOT_SEE_ADDED_DEVICES) from None
    except OwnerVisibilityUnavailable:
        raise HTTPException(status_code=503, detail=OWNER_VISIBILITY_UNAVAILABLE) from None

    try:
        resp = await _cabling_canvas_write(
            "PUT",
            f"/internal/forks/{reservation_id}/canvas",
            {"canvas_data": body.canvas_data},
            body=body,
            apply_within=FORK_DRAFT_APPLY_SECONDS,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=unavailable_detail(exc))
    return _relay_cabling_fork_response(resp)


def _usable_save_answer(data: Any) -> bool:
    """Whether a parsed save answer can drive the staging (issue #1577): an object
    with an integer `version_number` (not a boolean) and `released` and `built`
    each absent, null, or a list of objects (`ForkSaveResponse`)."""
    if not isinstance(data, dict):
        return False
    version = data.get("version_number")
    if not isinstance(version, int) or isinstance(version, bool):
        return False
    for key in ("released", "built"):
        delta = data.get(key)
        if delta is not None and (
            not isinstance(delta, list) or not all(isinstance(d, dict) for d in delta)
        ):
            return False
    return True


class PortClaimHolder(BaseModel):
    """What the port-claim 409 adds to a conflict whose holder the caller may see
    (issue #2068): the holder's purpose (issue #2153, one bounded line), owner name,
    and booked window, as the calendar shows them."""

    purpose: str | None
    owner_name: str
    start_time: datetime
    end_time: datetime

    @field_validator("start_time", "end_time")
    @classmethod
    def as_utc_instant(cls, value: datetime) -> datetime:
        """The stored time as an aware UTC instant: SQLite reads one back naive, and a
        naive stored time is UTC."""
        return to_utc_instant(value)


def _is_port_claim_detail(detail: object) -> bool:
    """Whether a relayed 409 detail is cabling's port conflict: an object whose
    `conflicts` is a non-empty list of objects (ADR 0006 Decision 4)."""
    if not isinstance(detail, dict):
        return False
    conflicts = detail.get("conflicts")
    return (
        isinstance(conflicts, list)
        and bool(conflicts)
        and all(isinstance(c, dict) for c in conflicts)
    )


async def _name_port_claim_holders(
    db: AsyncSession,
    detail: dict,
    user_id: uuid.UUID,
    role: str,
    token: str,
) -> dict:
    """Cabling's port-conflict detail with `purpose`, `owner_name`, `start_time`, and
    `end_time` added to each conflict whose holder the caller may see (issues #2068,
    #2153).

    The rule is `herd_common.reservation_names.may_see_reservation`: the calendar's
    (RES-CAL-1, RES-CAL-3), widened to the caller's own reservations. An admin sees
    every holder; a non-admin sees a holder they own, or one all of whose devices are
    visible to them, read through `_fetch_visible_device_ids_strict` and asked only
    when a holder is another user's. When that lookup cannot be answered a non-admin
    sees no other user's holder, and none at all when the caller's visible set is
    empty. A conflict whose `reservation_id` is not a UUID, or names no reservation, is
    relayed as cabling sent it; nothing cabling sent is removed or changed.
    """
    conflicts: list[dict] = detail["conflicts"]
    ids = {
        uuid.UUID(c["reservation_id"]) for c in conflicts if _is_uuid_text(c.get("reservation_id"))
    }
    holders = await reservations_by_ids(db, ids)
    is_admin = role in ("admin", "superadmin")
    visible: set[uuid.UUID] = set()
    if not is_admin and any(h.user_id != user_id for h in holders.values()):
        try:
            visible = {
                uuid.UUID(v)
                for v in await _fetch_visible_device_ids_strict(user_id, token)
                if _is_uuid_text(v)
            }
        except VisibleDevicesUnavailable:
            visible = set()
    holders = {
        rid: h
        for rid, h in holders.items()
        if may_see_reservation(
            owner_id=h.user_id,
            device_ids=h.device_ids,
            caller_id=user_id,
            is_admin=is_admin,
            visible_device_ids=visible,
        )
    }
    named: list[dict] = []
    for conflict in conflicts:
        rid = conflict.get("reservation_id")
        holder = holders.get(uuid.UUID(rid)) if _is_uuid_text(rid) else None
        if holder is None:
            named.append(conflict)
            continue
        named.append(
            {
                **conflict,
                **PortClaimHolder(
                    purpose=purpose_as_name(holder.purpose),
                    owner_name=holder.owner_name or "",
                    start_time=holder.start_time,
                    end_time=holder.end_time,
                ).model_dump(mode="json"),
            }
        )
    return {**detail, "conflicts": named}


async def _forward_fork_save(
    db: AsyncSession, reservation_id: uuid.UUID, user_id: uuid.UUID, body: ForkSaveBody
) -> httpx.Response:
    """Send a save to cabling for the device set the reservation holds as it is sent
    (`for_device_set`, RES-FORK-28). Every try falls under the one time limit the first
    began with, and none is sent for a reservation that is no longer ACTIVE."""
    began: float | None = None

    async def send(devices: DeviceSet) -> httpx.Response:
        nonlocal began
        if devices.status != ReservationStatus.ACTIVE:
            raise HTTPException(status_code=409, detail=FORK_SAVE_REQUIRES_ACTIVE)
        now = time.monotonic()
        began = now if began is None else began
        return await _cabling_canvas_write(
            "POST",
            f"/internal/forks/{reservation_id}/save",
            {
                "canvas_data": body.canvas_data,
                "created_by": str(user_id),
                **devices.as_fields(),
            },
            body=body,
            apply_within=max(FORK_SAVE_APPLY_SECONDS - (now - began), 0.0),
        )

    try:
        resp, _devices = await for_device_set(reservation_id, send, db=db)
    except DeviceSetKeptChanging as exc:
        raise HTTPException(
            status_code=503,
            detail={"error": FORK_DEVICE_SET_CHANGED_ERROR, "message": str(exc)},
        ) from None
    return resp


@router.post("/{reservation_id}/fork/save")
# A canvas: a large JSON body (issue #1484).
@extends_body_limit(lambda: LARGE_JSON_BODY_BYTES)
async def save_reservation_fork(
    reservation_id: uuid.UUID,
    body: ForkSaveBody,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    """Reconcile the reservation's fork against the submitted canvas (ADR 0006).

    Owner-or-admin gated and ACTIVE-only (409 otherwise). Forwards to cabling's
    save-reconcile, stamping created_by with the authenticated user, and
    member_device_ids from the reservation's own device set (D5, the 2026-09-04
    fork endpoint-membership fix; admins get the same check, PATCH-add is the way
    to bring a device into the reservation) with its number (`_forward_fork_save`): when
    an edit of the set came first, the save is judged by the set after it, and a save
    outrun three times answers 503 `fork_device_set_changed`. Cabling's structured
    409 (cross-reservation port conflict, an ARCHIVED fork, or fork_device_not_member
    naming the offending device ids) relays to the user, the port conflict with
    each holder's purpose, owner name, and window added where the caller may see that booking
    (`_name_port_claim_holders`, issue #2068); a failure while naming leaves cabling's
    409 as it was, with no holder named.
    """
    user_id = uuid.UUID(payload["sub"])
    role = payload.get("role", "user")
    reservation = await _load_owned_or_admin(db, reservation_id, user_id, role)
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found")
    if reservation.status != ReservationStatus.ACTIVE:
        raise HTTPException(status_code=409, detail=FORK_SAVE_REQUIRES_ACTIVE)

    try:
        resp = await _forward_fork_save(db, reservation_id, user_id, body)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=unavailable_detail(exc))
    # One clock read when cabling's answer arrives: the save's time in the activity
    # ledger (issue #1945, RES-ACTIVITY-10).
    saved_at = datetime.now(timezone.utc)

    # A port-conflict 409 names each holder where the caller may see it (issue #2068).
    if resp.status_code == 409:
        detail = _cabling_detail(resp, fallback=None)
        if _is_port_claim_detail(detail):
            try:
                detail = await _name_port_claim_holders(
                    db, detail, user_id, role, credentials.credentials
                )
            except Exception as exc:
                # Naming is a courtesy on a refusal that already happened: a failure
                # in it leaves cabling's 409 as it was, with no holder named. Only
                # the class name is logged.
                logger.warning(
                    "port claim holders not named for reservation %s: %s",
                    reservation_id,
                    type(exc).__name__,
                    extra={
                        "action": "port_claim_holders_unnamed",
                        "reservation_id": str(reservation_id),
                        "error_class": type(exc).__name__,
                    },
                )
            raise HTTPException(status_code=409, detail=detail)

    # Relay first: this raises the mapped user-facing error on a cabling 4xx/5xx (the
    # ARCHIVED 409, a port-conflict 409, or a 503), so nothing is staged when the save
    # did not commit (ADR 0007 Decision 2; the archive/409 path stages nothing).
    data = _relay_cabling_fork_response(resp, unreadable_detail=FORK_SAVE_ANSWER_UNREADABLE)

    # Save succeeded cabling-side: stage reservation.wiring_changed and advance the
    # fork_wiring_ledger in one commit (ADR 0007 Decision 2 and 3). released/built are
    # cabling's per-wire delta arrays, relayed verbatim. Staging is best-effort at the
    # request boundary: a failure here leaves the ledger behind cabling's committed
    # version, and the standing sweeper heals it on a later tick, so it must never turn
    # a durable save into a user-facing error. The user-facing save response (`data`)
    # is returned unchanged either way.
    if not _usable_save_answer(data):
        # Issue #1577: a parsed answer of the wrong shape stages nothing (its delta
        # cannot be trusted) and is relayed unchanged; the sweep heal stages a
        # delta-less reconcile for the version cabling committed.
        logger.warning(
            "wiring_changed staging skipped for reservation %s: the save answer is "
            "not the declared shape; sweeper will heal",
            reservation_id,
            extra={
                "action": "wiring_changed_stage_failed",
                "reservation_id": str(reservation_id),
                "reason": "wrong_shape",
            },
        )
        return data
    released = data.get("released") or []
    built = data.get("built") or []
    try:
        await stage_wiring_changed(
            db,
            reservation_id,
            data["version_number"],
            released=released,
            built=built,
        )
    except Exception:
        await db.rollback()
        logger.error(
            "wiring_changed staging failed for reservation %s; sweeper will heal",
            reservation_id,
            extra={"action": "wiring_changed_stage_failed", "reservation_id": str(reservation_id)},
            exc_info=True,
        )
    await _record_fork_save_activity_best_effort(
        db, reservation_id, released=released, built=built, at=saved_at
    )
    return data


FORK_SAVE_ACTIVITY_FAILED_ACTION = "fork_save_activity_failed"


async def _record_fork_save_activity_best_effort(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    *,
    released: list[dict],
    built: list[dict],
    at: datetime,
) -> None:
    """Record a save cabling accepted as activity (issue #1945, RES-ACTIVITY-10), in its
    own transaction after the wiring staging, whichever way that went. Never raises: a
    failure is rolled back and logged once at ERROR with `action`
    `fork_save_activity_failed`, the reservation id, and the exception's class name
    only, so recording activity can never turn a durable save into an error."""
    try:
        await record_fork_save_activity(db, reservation_id, released=released, built=built, at=at)
        await db.commit()
    except Exception as exc:
        # A rollback that fails too (a broken connection) is left to the session's
        # close; the line below names the recording's own failure.
        with contextlib.suppress(Exception):
            await db.rollback()
        logger.error(
            "fork save activity not recorded for reservation %s (%s)",
            reservation_id,
            type(exc).__name__,
            extra={
                "action": FORK_SAVE_ACTIVITY_FAILED_ACTION,
                "reservation_id": str(reservation_id),
                "error_class": type(exc).__name__,
            },
        )


@router.get("/{reservation_id}/fork/versions/{version_id}")
async def get_reservation_fork_version(
    reservation_id: uuid.UUID,
    version_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    """Return one fork version's full canvas payload (issue #622).

    Owner-or-admin gated, allowed for ANY reservation status: the same visibility
    rule as GET /{id}/fork, since previewing or diffing a past version of the
    as-built record after the reservation ends is the point. Forwards to cabling's
    internal version GET and relays its response verbatim, including a 404 for a
    version that does not exist or belongs to a different reservation's fork.
    """
    user_id = uuid.UUID(payload["sub"])
    role = payload.get("role", "user")
    reservation = await _load_owned_or_admin(db, reservation_id, user_id, role)
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found")

    try:
        resp = await _cabling_fork_call(
            "GET", f"/internal/forks/{reservation_id}/versions/{version_id}"
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=unavailable_detail(exc))
    return _relay_cabling_fork_response(resp)


@router.post("/{reservation_id}/fork/versions/{version_id}/restore")
async def restore_reservation_fork_version(
    reservation_id: uuid.UUID,
    version_id: uuid.UUID,
    body: ForkRestoreBody | None = None,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    """Restore the reservation's fork draft to one of its versions (issue #622).

    Owner-or-admin gated and ACTIVE-only, the same rule as the canvas PUT and save
    endpoints (409 FORK_RESTORE_REQUIRES_ACTIVE otherwise). Forwards to cabling's
    internal restore, which replaces ONLY the fork's draft canvas_data and sets a
    draft_restored_from_id marker on the fork row (revised after PR #623 review: it
    appends NO fork_versions row of its own, since a version means something was
    reconciled and the standing wiring-heal reconciler would otherwise misread the
    canvas-only change as a missed save; the marker rides until the next save, which
    carries it onto the version it appends and clears it). It never touches
    fork_connections, the wiring ledger, or the outbox, so unlike
    save_reservation_fork this proxy stages no reservation.wiring_changed event and
    advances no fork_wiring_ledger row. Cabling's 404 (foreign or missing version)
    and 409 (ARCHIVED fork) relay verbatim.
    """
    user_id = uuid.UUID(payload["sub"])
    role = payload.get("role", "user")
    reservation = await _load_owned_or_admin(db, reservation_id, user_id, role)
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found")
    if reservation.status != ReservationStatus.ACTIVE:
        raise HTTPException(status_code=409, detail=FORK_RESTORE_REQUIRES_ACTIVE)

    try:
        resp = await _cabling_canvas_write(
            "POST",
            f"/internal/forks/{reservation_id}/versions/{version_id}/restore",
            {},
            body=body,
            apply_within=FORK_DRAFT_APPLY_SECONDS,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=unavailable_detail(exc))
    return _relay_cabling_fork_response(resp)


@router.get("/{reservation_id}/wiring-status")
async def get_reservation_wiring_status(
    reservation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    """Return the reservation's layered per-connection wiring status (ADR 0009 phase 8).

    Owner-or-admin gated, allowed for ANY reservation status: reading the per-connection
    applied state (including FAILED rows needing retry, and the RELEASED/ACTIVE as-built
    record after the reservation ends) is the point, exactly like GET /{id}/fork. The
    relayed rows span all three layers since ADR 0009 Decision 7, each tagged with
    `layer`: L1 cross-connects, L2 VLAN memberships, and L3 route pins. Proxies
    execution's internal wiring-status endpoint and relays its structured response
    verbatim; an unreachable execution service maps to 503.
    """
    user_id = uuid.UUID(payload["sub"])
    role = payload.get("role", "user")
    reservation = await _load_owned_or_admin(db, reservation_id, user_id, role)
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found")

    try:
        resp = await _execution_wiring_call(
            "GET", f"/internal/reservations/{reservation_id}/wiring-status"
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=unavailable_detail(exc))
    return _relay_execution_response(resp)


@router.post("/{reservation_id}/wiring/retry")
async def retry_reservation_wiring(
    reservation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    """Reattempt the reservation's FAILED wiring rows now, across all layers.

    ADR 0007 Decision 6; layered (L1 cross-connects, L2 VLAN memberships, L3 route
    pins) since ADR 0009 phases 4-5, with each relayed outcome tagged `layer`.

    Owner-or-admin gated. Permitted for ACTIVE and the terminal statuses
    (COMPLETED/CANCELLED/FAILED); only PENDING and PENDING_PROVISION are refused with a
    pinned 409, since a not-yet-provisioned reservation has no wiring to reattempt. The
    old ACTIVE-only rule was relaxed by ADR 0009 phase 3 (issue #369): a stuck
    release-direction disconnect must be able to finish after a reservation ends, and
    the execution side scopes the wiring freeze to build-direction rows accordingly.
    Proxies execution's internal retry endpoint and relays its structured per-connection
    outcomes verbatim, including execution's own 409 (wiring frozen, build-only) and its
    503 (upstream unavailable); an unreachable execution service maps to 503.

    The relayed outcome vocabulary is seven-valued: reconnected, released, superseded,
    still_failed, not_retryable, frozen, and (issue #817) in_progress, a row the
    background retry channel already holds the drive claim for, so this call drove
    nothing for it. `outcome` is a plain string here and downstream, so a new value
    changes no schema.
    """
    user_id = uuid.UUID(payload["sub"])
    role = payload.get("role", "user")
    reservation = await _load_owned_or_admin(db, reservation_id, user_id, role)
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found")
    if reservation.status not in _WIRING_RETRY_ALLOWED_STATUSES:
        raise HTTPException(status_code=409, detail=WIRING_RETRY_NOT_PROVISIONED)

    try:
        resp = await _execution_wiring_call(
            "POST", f"/internal/reservations/{reservation_id}/wiring/retry"
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=unavailable_detail(exc))
    return _relay_execution_response(resp)


class VisibleDevicesUnavailable(Exception):
    """Inventory's visible-devices lookup could not be answered (issue #1000)."""


CALENDAR_VISIBILITY_UNAVAILABLE = (
    "Could not verify device visibility; reservations were not returned. Retry the request."
)


async def _fetch_visible_device_ids_strict(user_id: uuid.UUID, token: str) -> set[str]:
    """Fetch a user's visible device ids from inventory, or raise VisibleDevicesUnavailable.

    Forwards the caller's JWT: the inventory /device-groups/visible-devices
    endpoint is JWT-guarded (not internal-token), so the bearer token is what
    authenticates this call and lets inventory resolve the user's groups as the
    real user. A transport error, a non-200, and a body that is not
    `{"device_ids": [<str>, ...]}` all raise: none of them is an answer. The
    calendar route and POST /availability use this directly and fail closed
    (issues #1000, #1939).
    """
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{settings.inventory_service_url}/device-groups/visible-devices",
                params={"user_id": str(user_id)},
                headers={"Authorization": f"Bearer {token}"},
                timeout=10.0,
            )
    except Exception as exc:
        logger.warning("Failed to fetch visible devices for user %s", user_id)
        raise VisibleDevicesUnavailable("transport error") from exc
    if resp.status_code != 200:
        logger.warning("visible-devices returned %s for user %s", resp.status_code, user_id)
        raise VisibleDevicesUnavailable(f"status {resp.status_code}")
    try:
        data = read_json_body(resp, expect=object)
    except UpstreamBodyUnusable as exc:
        logger.warning("visible-devices returned a non-JSON body for user %s", user_id)
        raise VisibleDevicesUnavailable("unparseable body") from exc
    ids = data.get("device_ids") if isinstance(data, dict) else None
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        logger.warning("visible-devices returned a misshapen body for user %s", user_id)
        raise VisibleDevicesUnavailable("misshapen body")
    return set(ids)


def _owner_visible_device_ids_reader(token: str) -> OwnerVisibleDeviceIds:
    """The reader of a reservation owner's visible device ids for an admin's add to
    their reservation (RES-PATCH-7), an admin's fork canvas draft of it (RES-FORK-4),
    and the answer the page marks devices from (RES-PATCH-16): inventory is asked with
    the admin's token (inventory lets an admin ask about any user), and a lookup that
    cannot be answered raises, so the service refuses (issue #2164)."""

    async def owner_visible_device_ids(owner_id: uuid.UUID) -> set[str]:
        return await _fetch_visible_device_ids_strict(owner_id, token)

    return owner_visible_device_ids


async def _fetch_visible_device_ids(user_id: uuid.UUID, token: str) -> set[str] | None:
    """The create and PATCH visibility pre-check: like the strict fetch, None on failure.

    Returns None when the lookup cannot be answered, and the router then skips
    the 403 pre-check. That is safe on create and PATCH only because the device
    fetch that follows goes through inventory's POST /devices/batch with the
    caller's token, which omits every device outside a non-admin's visibility and
    fails closed, so an invisible device being booked or added is still refused as
    not found (RES-CREATE-8, RES-PATCH-7). Nothing that RETURNS reservations, or facts
    about them, may use this lenient form: the calendar and POST /availability use
    `_fetch_visible_device_ids_strict` and fail closed (issues #1000, #1939).
    """
    try:
        return await _fetch_visible_device_ids_strict(user_id, token)
    except VisibleDevicesUnavailable:
        return None
