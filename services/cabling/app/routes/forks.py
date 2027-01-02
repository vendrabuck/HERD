"""Internal fork lifecycle endpoints (issue #25, Phase 2).

Reservations is the lifecycle authority and calls cabling at activation to create
the editable per-reservation fork. All endpoints here are service-to-service and
guarded by X-Internal-Token exactly like validate_topology_internal: the booking
user does not necessarily own the parent topology, so a JWT-forward would 403.

See docs/design/0001-editable-reservation-topologies.md (Decision 2).
"""

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from fastapi.security import HTTPAuthorizationCredentials
from herd_common.internal_auth import internal_token_matches
from herd_common.validation_errors import (
    FORWARD_ENVELOPE_BYTES,
    LARGE_JSON_BODY_BYTES,
    extends_body_limit,
)
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.config import settings
from app.database import get_db
from app.dependencies import get_current_user_payload
from app.models.connection import Connection
from app.models.fork import (
    ForkConnection,
    ForkL3Route,
    ForkStatus_ACTIVE,
    ForkStatus_ARCHIVED,
    ForkVersion,
    ReservationFork,
)
from app.schemas.fork import (
    ActiveForkEntry,
    ActiveForkListResponse,
    DeviceSetTold,
    ForkArchiveResponse,
    ForkByDeviceResponse,
    ForkCanvasUpdate,
    ForkCanvasUpdateResponse,
    ForkConnectionDelta,
    ForkConnectionResponse,
    ForkCreate,
    ForkCreateResponse,
    ForkDetailResponse,
    ForkDevicesBatchRequest,
    ForkDevicesBatchResponse,
    ForkL3RouteResponse,
    ForkPruneRequest,
    ForkPruneResponse,
    ForkRestoreRequest,
    ForkRestoreResponse,
    ForkSaveRequest,
    ForkSaveResponse,
    ForkValidateRequest,
    ForkVersionDetailResponse,
    ForkVersionSummary,
    SkippedConstrainedEdgeResponse,
)
from app.schemas.topology import TopologyValidationResponse
from app.services.canvas_nodes import strip_device_nodes
from app.services.canvas_shape import (
    readable_canvas_or_none,
    require_readable_canvas,
    stored_canvas_problem,
)
from app.services.fork_canvas_origin import version_seen
from app.services.fork_device_set import take_device_set
from app.services.fork_instances import draw_instances
from app.services.fork_save_service import (
    DEVICE_TYPES_UNAVAILABLE_DETAIL,
    LINKS_UNWIREABLE_MESSAGE,
    PATH_CHOICE_ATTEMPTS,
    ForkLines,
    RestartPathChoice,
    UnwireableEdge,
    WireSpec,
    assert_endpoints_are_members_of_the_newest_set,
    gate_l3_intent,
    l3_intent_changed,
    load_fork_lines,
    load_fork_path_inputs,
    prune_fork_devices,
    resolve_canvas_wiring,
    save_fork,
    touched_devices_from_specs,
    unwireable_as_invalid_edges,
    wired_ports_from_specs,
)
from app.services.fork_service import create_fork
from app.services.fork_write_order import commit_in_time, forget_marks, take_turn
from app.services.l3_intent import merge_candidates_by_device, walk_l3_nodes
from app.services.topology_validation import validate_canvas_edges, validate_fork_wiring
from app.services.visible_devices import resolve_caller_visibility

router = APIRouter(prefix="/internal/forks", tags=["forks"])

# Cap on the connection id sample the by-device lookup returns (issue #940); the
# count beside it is always the true total.
CONNECTION_ID_SAMPLE_LIMIT = 10

# The answer to a fork save or canvas PUT of a canvas with no nodes while the stored
# draft does not have the shape and the fork holds wiring (TOPO-SHAPE-8).
EMPTY_CANVAS_OVER_UNREADABLE_DRAFT_DETAIL = (
    "The stored draft cannot be read and this fork holds wiring; restore a saved "
    "version, or rebuild the canvas, before saving a canvas with no nodes"
)


# The save's 503 when path choice cannot read device types. An object with an `error`, as
# every 503 of a save that stored nothing: the editor reads any other 503 of a Commit as
# one that may still be stored (TOPO-UIFORK-19).
SAVE_DEVICE_TYPES_UNAVAILABLE_DETAIL = {
    "error": "device_types_unavailable",
    "message": DEVICE_TYPES_UNAVAILABLE_DETAIL,
}

# `fork_versions.link_paths` grows with the fork's links and every version stores it.
# Only the latest version's is ever read (path choice, prune, and `_fork_lines`), so
# the version reads here, which answer canvases and summaries, leave it unloaded.
_WITHOUT_LINK_PATHS = defer(ForkVersion.link_paths)


async def _saved_canvas_in_its_place(latest: ForkVersion | None) -> dict | None:
    """What the fork read answers in place of a draft without the shape: the canvas
    of the latest saved version, which the fork's wiring rows were reconciled to,
    when that one has the shape; otherwise None (TOPO-SHAPE-8)."""
    if latest is None:
        return None
    return await readable_canvas_or_none(latest.canvas_data, kind="fork_version", row_id=latest.id)


async def _answered_draft(
    db: AsyncSession, fork: ReservationFork, latest: ForkVersion | None
) -> tuple[dict | None, int]:
    """The canvas the fork read answers, and the version it was made from (TOPO-ORDER-4):
    the draft when it has the shape; when it does not, ``_saved_canvas_in_its_place``
    (TOPO-SHAPE-8), with the instances that version may lack. No canvas stays none, also
    then: it says the draft is unreadable."""
    draft = await readable_canvas_or_none(fork.canvas_data, kind="fork", row_id=fork.id)
    if draft is not None or fork.canvas_data is None:
        return draft, fork.draft_from_version
    saved = await _saved_canvas_in_its_place(latest)
    if latest is None or saved is None:
        return None, fork.draft_from_version
    return await draw_instances(db, fork.id, saved), latest.version_number


async def _latest_fork_version(db: AsyncSession, fork: ReservationFork) -> ForkVersion | None:
    """The fork's version with the highest number, the one the fork read answers in
    place of a draft without the shape. Its stored link paths are not loaded."""
    return (
        (
            await db.execute(
                select(ForkVersion)
                .options(_WITHOUT_LINK_PATHS)
                .where(ForkVersion.fork_id == fork.id)
                .order_by(ForkVersion.version_number.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )


async def _fork_lines(
    db: AsyncSession, latest: ForkVersion | None, rows: list[ForkConnection]
) -> ForkLines:
    """The lines ``rows``, a fork's wiring, serve, read from its latest version
    (TOPO-FORK-27)."""
    canvas = await _saved_canvas_in_its_place(latest)
    paths = None
    if latest is not None:
        paths = await db.scalar(select(ForkVersion.link_paths).where(ForkVersion.id == latest.id))
    return await load_fork_lines(canvas, paths, rows)


async def _refuse_empty_canvas_over_unreadable_draft(
    db: AsyncSession, fork: ReservationFork, canvas: dict
) -> None:
    """409 ``EMPTY_CANVAS_OVER_UNREADABLE_DRAFT_DETAIL`` for a canvas with no nodes
    when the fork read answers no canvas over a draft without the shape (the
    latest saved version is missing, null, or without the shape too) and the fork
    holds a connection or an L3 route row: such a canvas is what an editor opened
    on that read would send. When the read answers the latest saved canvas, a
    canvas with no nodes is a deliberate clear and saves as any other
    (TOPO-SHAPE-8)."""
    if canvas.get("nodes"):
        return
    if await stored_canvas_problem(fork.canvas_data) is None:
        return
    if await _saved_canvas_in_its_place(await _latest_fork_version(db, fork)) is not None:
        return
    for model in (ForkConnection, ForkL3Route):
        held = await db.execute(select(model.id).where(model.fork_id == fork.id).limit(1))
        if held.first() is not None:
            raise HTTPException(status_code=409, detail=EMPTY_CANVAS_OVER_UNREADABLE_DRAFT_DETAIL)


def _check_internal_token(token: str) -> None:
    if not internal_token_matches(token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")


def _refuse_archived(fork: ReservationFork) -> None:
    """Raise the 409 of a write to a frozen fork (ADR 0006 Decision 5)."""
    if fork.status == ForkStatus_ARCHIVED:
        raise HTTPException(status_code=409, detail="Fork is archived and cannot be edited")


def _refuse_unwireable(edges: tuple[UnwireableEdge, ...]) -> None:
    """Raise the 409 of a save with lines that have no path (BB-PATH-3), in validation's
    form, before anything is built."""
    if edges:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "fork_links_unwireable",
                "message": LINKS_UNWIREABLE_MESSAGE,
                "invalid_edges": [
                    edge.model_dump(mode="json") for edge in unwireable_as_invalid_edges(edges)
                ],
            },
        )


async def _load_fork(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    *,
    for_update: bool = False,
    refresh: bool = False,
) -> ReservationFork:
    """Load the fork row for a reservation, optionally under a row lock.

    Issue #626: restore and save both read-modify-write draft_restored_from_id
    and canvas_data with no coordination, so a restore that commits between a
    save's read and its commit is silently overwritten by the save's stale
    in-memory copy. The invariant is that a restore marker is either consumed by
    exactly one appended fork_versions row or still present on the fork row,
    never lost. ``for_update=True`` takes ``FOR UPDATE`` on the row (SQLAlchemy
    only emits it on dialects that support it, so this is a no-op on the SQLite
    engine the unit suites use); every writer that passes it must hold the lock
    from this load through its own final commit or rollback, not release and
    reacquire mid-request. GET routes never pass it: they only read.

    ``refresh=True`` (S1 review fix, round 2 on 2ade362c) adds
    ``populate_existing=True`` to the SELECT's execution options. Proven live by
    the review: a caller that already loaded this row once in the SAME session
    (``save_fork_internal``'s unlocked pre-gate load, re-loaded ``for_update``
    after the gate) gets back the SAME Python object from SQLAlchemy's identity
    map by default, with whatever column values it had at the FIRST load, even
    though the second SELECT's ``FOR UPDATE`` genuinely re-reads and locks the
    row at the database. Without this, a concurrent archive or restore that
    committed between the two loads is invisible to the caller despite the lock
    having just proven the row's current committed state. Every caller that
    re-loads a fork it already holds in this session within one request must
    pass this; a caller's first load in a request needs it only if another
    reference to the same row could already be memoized in that session (none
    of the current single-load routes are).
    """
    stmt = select(ReservationFork).where(ReservationFork.reservation_id == reservation_id)
    if for_update:
        stmt = stmt.with_for_update()
    if refresh:
        stmt = stmt.execution_options(populate_existing=True)
    fork = (await db.execute(stmt)).scalar_one_or_none()
    if fork is None:
        raise HTTPException(status_code=404, detail="Fork not found")
    return fork


async def _load_fork_version(
    db: AsyncSession, fork_id: uuid.UUID, version_id: uuid.UUID
) -> ForkVersion:
    version = await db.get(ForkVersion, version_id, options=[_WITHOUT_LINK_PATHS])
    if version is None or version.fork_id != fork_id:
        raise HTTPException(status_code=404, detail="Version not found")
    return version


def _to_delta(spec: WireSpec) -> ForkConnectionDelta:
    """Map a resolved WireSpec to its wire-facing ForkConnectionDelta shape."""
    return ForkConnectionDelta(
        device_a_id=spec.device_a_id,
        port_a=spec.port_a,
        device_b_id=spec.device_b_id,
        port_b=spec.port_b,
        layer=spec.layer,
        physical_connection_id=spec.physical_connection_id,
        edge_key=spec.edge_key,
    )


@router.post("", response_model=ForkCreateResponse, status_code=status.HTTP_201_CREATED)
# The instances it names carry two names each, which together can pass the default.
@extends_body_limit(lambda: LARGE_JSON_BODY_BYTES)
async def create_fork_internal(
    body: ForkCreate,
    x_internal_token: str = Header(..., alias="X-Internal-Token"),
    db: AsyncSession = Depends(get_db),
):
    """Create-or-return the fork for a reservation at activation.

    Idempotent on reservation_id (a retried activation returns the existing fork).
    Deep-copies the pinned parent canvas, snapshots the parent's relevant physical
    connections into fork_connections, and writes fork_versions v1. The fork it returns
    draws each of ``instances``, the draft of an existing one included (TOPO-INST-1).
    """
    _check_internal_token(x_internal_token)

    fork = await create_fork(
        db,
        reservation_id=body.reservation_id,
        parent_topology_id=body.parent_topology_id,
        parent_version_id=body.parent_version_id,
        member_device_ids=set(body.member_device_ids),
        created_by=body.created_by or "system",
        device_set_number=body.device_set_number,
        instances=body.instances,
    )

    version_number = (
        await db.execute(
            select(func.max(ForkVersion.version_number)).where(ForkVersion.fork_id == fork.id)
        )
    ).scalar() or 1

    return ForkCreateResponse(fork_id=fork.id, version_number=version_number)


@router.get("", response_model=ActiveForkListResponse)
async def list_active_forks_internal(
    skip: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=1000),
    x_internal_token: str = Header(..., alias="X-Internal-Token"),
    db: AsyncSession = Depends(get_db),
):
    """List reservation_ids of every fork still in status ACTIVE (issue #25 P3a).

    Feeds reservations' standing archive reconciler (ADR 0006 Decision 5): cabling
    keeps a fork ACTIVE until reservations archives it on teardown, so an ACTIVE
    fork whose reservation has ended (a crash between the terminal transition and
    the best-effort archive, or any pre-phase-3 fork that predates the teardown
    wiring) is a zombie that false-contends for port claims. This is the read side;
    reservations decides which of these to freeze. ARCHIVED forks are never listed,
    so an already-frozen fork drops out naturally. Ordered by created_at, then id
    (issue #1589), a total order, so offset pages are disjoint.
    """
    _check_internal_token(x_internal_token)

    total = (
        await db.execute(
            select(func.count())
            .select_from(ReservationFork)
            .where(ReservationFork.status == ForkStatus_ACTIVE)
        )
    ).scalar() or 0

    rows = (
        await db.execute(
            select(ReservationFork.id, ReservationFork.reservation_id)
            .where(ReservationFork.status == ForkStatus_ACTIVE)
            # Oldest first, then id ascending (issue #1589), so offset pages are disjoint.
            .order_by(ReservationFork.created_at, ReservationFork.id)
            .offset(skip)
            .limit(limit)
        )
    ).all()

    # Latest fork_version per fork on this page, in one grouped query (ADR 0007
    # Decision 2). A fork always has at least a v1 from create_fork, so a missing
    # row would be anomalous; default to 0 so the heal treats it as "behind" rather
    # than crashing.
    # The same grouped query carries the latest created_at among each fork's versions
    # (issue #2107), the time execution's wiring lag sweep measures a lag from.
    fork_ids = [fork_id for fork_id, _ in rows]
    latest_by_fork: dict[uuid.UUID, int] = {}
    saved_at_by_fork: dict[uuid.UUID, datetime] = {}
    if fork_ids:
        version_rows = (
            await db.execute(
                select(
                    ForkVersion.fork_id,
                    func.max(ForkVersion.version_number),
                    func.max(ForkVersion.created_at),
                )
                .where(ForkVersion.fork_id.in_(fork_ids))
                .group_by(ForkVersion.fork_id)
            )
        ).all()
        latest_by_fork = {fork_id: version for fork_id, version, _ in version_rows}
        saved_at_by_fork = {fork_id: saved_at for fork_id, _, saved_at in version_rows}

    return ActiveForkListResponse(
        reservation_ids=[reservation_id for _, reservation_id in rows],
        forks=[
            ActiveForkEntry(
                reservation_id=reservation_id,
                latest_fork_version=latest_by_fork.get(fork_id, 0),
                latest_saved_at=saved_at_by_fork.get(fork_id),
            )
            for fork_id, reservation_id in rows
        ],
        total=total,
        skip=skip,
        limit=limit,
    )


@router.get("/by-device/{device_id}", response_model=ForkByDeviceResponse)
async def list_forks_by_device_internal(
    device_id: uuid.UUID,
    x_internal_token: str = Header(..., alias="X-Internal-Token"),
    db: AsyncSession = Depends(get_db),
):
    """What in cabling still names a device (issues #900 and #940).

    The path says "forks" for historical reasons (it shipped in #900 as the fork
    lookup); it now answers the whole question inventory's admin device DELETE
    guard asks, in ONE call: `reservation_ids` (live fork wiring, below) plus
    `connection_count` and `connection_ids` (plain `Connection` rows naming the
    device as device_a_id or device_b_id; a loopback row counts once, the id
    sample is sorted by string form and capped at CONNECTION_ID_SAMPLE_LIMIT while
    the count stays the true total). Unknown or uncabled device: zero and empty.

    Fork part: feeds the guard. A switch that is only a transit
    hop on a saved fork is in no reservations `reservation_devices` row, so the
    reservations-side membership lookup cannot see it; this reads the wiring
    itself: the distinct reservation_ids of every non-ARCHIVED fork with a
    fork_connections row naming the device as device_a_id or device_b_id, at
    either layer. ARCHIVED forks are frozen history and never count (a fork is
    archived when its reservation goes terminal, while execution's hardware
    teardown runs asynchronously afterwards, so a delete just after a cancel can
    still precede the release; documented, not closed). An unknown device id is
    an empty list, not a 404: absence is an answer here. Sorted by string form
    for a stable response. Registered before the `/{reservation_id}` routes so
    the literal prefix is never captured as an id.
    """
    _check_internal_token(x_internal_token)

    rows = (
        await db.execute(
            select(ReservationFork.reservation_id)
            .join(ForkConnection, ForkConnection.fork_id == ReservationFork.id)
            .where(
                ReservationFork.status != ForkStatus_ARCHIVED,
                or_(
                    ForkConnection.device_a_id == device_id,
                    ForkConnection.device_b_id == device_id,
                ),
            )
            .distinct()
        )
    ).all()

    conn_where = or_(Connection.device_a_id == device_id, Connection.device_b_id == device_id)
    connection_count = (
        await db.execute(select(func.count()).select_from(Connection).where(conn_where))
    ).scalar_one()
    sample = (
        await db.execute(
            select(Connection.id)
            .where(conn_where)
            .order_by(cast(Connection.id, String))
            .limit(CONNECTION_ID_SAMPLE_LIMIT)
        )
    ).all()
    connection_ids = [c for (c,) in sample]
    return ForkByDeviceResponse(
        reservation_ids=sorted({r for (r,) in rows}, key=str),
        connection_count=connection_count,
        connection_ids=connection_ids,
    )


@router.post("/devices/batch", response_model=ForkDevicesBatchResponse)
async def get_fork_devices_batch_internal(
    body: ForkDevicesBatchRequest,
    x_internal_token: str = Header(..., alias="X-Internal-Token"),
    db: AsyncSession = Depends(get_db),
):
    """Devices a batch of reservations consumed, for transit-gear reporting (#646 P3).

    For each reservation_id that has a fork (ACTIVE or ARCHIVED), returns the
    sorted distinct union of device_a_id/device_b_id across all of its
    fork_connections rows, both layers. A reservation with no fork (never
    activated, or dynamic-only) is absent from the map; the caller (reservations'
    utilization report) treats absence as "no path data" and reports zero transit
    devices for it. One join query, no per-reservation loop, so the 500-id cap on
    the request keeps this to a single bounded round trip regardless of how many
    reservations a report window covers.
    """
    _check_internal_token(x_internal_token)

    rows = (
        await db.execute(
            select(
                ReservationFork.reservation_id,
                ForkConnection.device_a_id,
                ForkConnection.device_b_id,
            )
            .join(ForkConnection, ForkConnection.fork_id == ReservationFork.id)
            .where(ReservationFork.reservation_id.in_(body.reservation_ids))
        )
    ).all()

    devices_by_reservation: dict[uuid.UUID, set[uuid.UUID]] = {}
    for reservation_id, device_a_id, device_b_id in rows:
        bucket = devices_by_reservation.setdefault(reservation_id, set())
        bucket.add(device_a_id)
        bucket.add(device_b_id)

    return ForkDevicesBatchResponse(
        devices={
            str(reservation_id): sorted(device_ids, key=str)
            for reservation_id, device_ids in devices_by_reservation.items()
        }
    )


FORK_VISIBILITY_UNAVAILABLE = (
    "Could not verify device visibility; the fork was not returned. Retry the request."
)


def _decode_on_behalf_of(authorization: str) -> dict:
    """Verify a forwarded user bearer with the same verifier every user route uses.

    A value that is not ``Bearer <token>``, or a token that does not verify, is the
    standard 401: an on-behalf-of read never degrades to the unredacted service view.
    """
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status_code=401,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return get_current_user_payload(
        HTTPAuthorizationCredentials(scheme="Bearer", credentials=token.strip())
    )


def _redact_fork_connection(
    row: ForkConnection, visible_device_ids: set[uuid.UUID]
) -> ForkConnectionResponse:
    """One fork wiring row as a user with ``visible_device_ids`` may see it (#1008).

    An end on a hidden device loses its device id and port, the row loses its
    physical cable id, and ``hidden`` is set: pathfind's transit-hop redaction
    (issue #763) applied to a stored hop.
    """
    out = ForkConnectionResponse.model_validate(row)
    a_hidden = row.device_a_id not in visible_device_ids
    b_hidden = row.device_b_id not in visible_device_ids
    if not (a_hidden or b_hidden):
        return out
    update: dict = {"hidden": True, "physical_connection_id": None}
    if a_hidden:
        update.update(device_a_id=None, port_a=None)
    if b_hidden:
        update.update(device_b_id=None, port_b=None)
    return out.model_copy(update=update)


@router.get("/{reservation_id}", response_model=ForkDetailResponse)
async def get_fork_internal(
    reservation_id: uuid.UUID,
    x_internal_token: str = Header(..., alias="X-Internal-Token"),
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """Return a reservation's fork: metadata, current canvas, wiring, and versions.

    404 when no fork exists yet (reservations lazy-creates on first edit through the
    idempotent POST above). Read-only; issue #25 P3a, ADR 0006 Decision 2.

    Issue #1008: a caller that also forwards a user's bearer as ``Authorization``
    (reservations' owner read, ``InternalTokenAuth.on_behalf_of``) gets the wiring
    as that user may see it: for a non-admin, every hop end on a device outside the
    user's visibility is redacted (``_redact_fork_connection``), resolved through
    ``resolve_caller_visibility``; an unanswerable lookup is a 503 and nothing is
    returned. An admin, and a service caller with no ``Authorization`` (execution's
    ``_fetch_fork_intended_wires``, which must see every hop), get every row as
    stored.
    """
    _check_internal_token(x_internal_token)
    visible_device_ids: set[uuid.UUID] | None = None
    if authorization is not None:
        visible_device_ids = await resolve_caller_visibility(
            _decode_on_behalf_of(authorization),
            authorization,
            unavailable_detail=FORK_VISIBILITY_UNAVAILABLE,
        )
    fork = await _load_fork(db, reservation_id)

    connections = (
        (
            await db.execute(
                select(ForkConnection)
                .where(ForkConnection.fork_id == fork.id)
                .order_by(ForkConnection.created_at)
            )
        )
        .scalars()
        .all()
    )
    versions = (
        (
            await db.execute(
                select(ForkVersion)
                .options(_WITHOUT_LINK_PATHS)
                .where(ForkVersion.fork_id == fork.id)
                .order_by(ForkVersion.version_number.desc())
            )
        )
        .scalars()
        .all()
    )
    # TOPO-FORK-27: each wire answers the key of the line it serves now, so execution
    # groups the hops of a fork saved before #2283 as its canvas draws them.
    lines = await _fork_lines(db, versions[0] if versions else None, connections)
    keys = lines.key_by_cable()
    # ADR 0014 phase 1 (issue #34): the fork's resolved L3 routing intent, sorted
    # by (device_id, route_key) so the response is deterministic regardless of
    # insertion order.
    l3_routes = (
        (
            await db.execute(
                select(ForkL3Route)
                .where(ForkL3Route.fork_id == fork.id)
                .order_by(ForkL3Route.device_id, ForkL3Route.route_key)
            )
        )
        .scalars()
        .all()
    )

    # A draft that fails the shape check is answered by the latest saved version's
    # canvas, or as null, never refused: the wiring, versions, and routes beside it are
    # what execution reads (TOPO-SHAPE-8).
    answered, draft_from_version = await _answered_draft(
        db, fork, versions[0] if versions else None
    )

    # Read-side strip (belt and braces, see routes/topologies.py's
    # get_topology): never mutates fork.canvas_data itself, only the value
    # handed to the response.
    return ForkDetailResponse(
        id=fork.id,
        reservation_id=fork.reservation_id,
        parent_topology_id=fork.parent_topology_id,
        parent_version_id=fork.parent_version_id,
        status=fork.status,
        canvas_data=strip_device_nodes(answered),
        draft_from_version=draft_from_version,
        draft_restored_from_id=fork.draft_restored_from_id,
        created_at=fork.created_at,
        updated_at=fork.updated_at,
        connections=[
            (
                ForkConnectionResponse.model_validate(c)
                if visible_device_ids is None
                else _redact_fork_connection(c, visible_device_ids)
            ).model_copy(update={"edge_key": lines.key_of(c, keys)})
            for c in connections
        ],
        wires_keyed_by_line=True,
        versions=[ForkVersionSummary.model_validate(v) for v in versions],
        l3_routes=[ForkL3RouteResponse.model_validate(r) for r in l3_routes],
    )


@router.get(
    "/{reservation_id}/versions/{version_id}",
    response_model=ForkVersionDetailResponse,
)
async def get_fork_version_internal(
    reservation_id: uuid.UUID,
    version_id: uuid.UUID,
    x_internal_token: str = Header(..., alias="X-Internal-Token"),
    db: AsyncSession = Depends(get_db),
):
    """Return one fork_versions row's full canvas payload (issue #622).

    The read side of the history panel's version preview and diff: unlike the GET
    above, this carries the version's own canvas_data rather than the fork's current
    draft. 404 when the fork does not exist, or when the version exists but belongs
    to a different fork (never leaks a foreign version's existence). Read-only; no
    status check, mirroring GET /{reservation_id} which is allowed for any
    reservation status.
    """
    _check_internal_token(x_internal_token)
    fork = await _load_fork(db, reservation_id)
    version = await _load_fork_version(db, fork.id, version_id)
    await require_readable_canvas(version.canvas_data, kind="fork_version", row_id=version.id)

    # Read-side strip (belt and braces, see get_fork_internal above).
    return ForkVersionDetailResponse(
        id=version.id,
        fork_id=version.fork_id,
        version_number=version.version_number,
        restored_from_id=version.restored_from_id,
        created_at=version.created_at,
        canvas_data=strip_device_nodes(version.canvas_data),
    )


@router.post(
    "/{reservation_id}/versions/{version_id}/restore",
    response_model=ForkRestoreResponse,
)
async def restore_fork_version_internal(
    reservation_id: uuid.UUID,
    version_id: uuid.UUID,
    body: ForkRestoreRequest | None = None,
    x_internal_token: str = Header(..., alias="X-Internal-Token"),
    db: AsyncSession = Depends(get_db),
):
    """Restore to draft: copy a version's canvas onto the fork's draft (issue #622).

    Restore-to-draft, never restore-and-reconcile (ADR 0006 addendum, 2026-08-28,
    revised after PR #623 review): this replaces ONLY the fork's draft canvas_data
    and sets draft_restored_from_id = version_id on the fork row. It deliberately
    appends NO fork_versions row of its own: a version means something was
    reconciled (see the loose canvas PUT just below, which also appends none), and
    the standing wiring-heal reconciler (ADR 0007 Decision 2) relies on cabling's
    latest fork_version only outrunning reservations' wiring ledger when a save's
    staging was actually missed. An appended version here would falsely trip that
    heal for a canvas-only change. The marker rides on the fork row until the next
    save consumes it (see save_fork_internal), so it is NOT cleared here.

    Never touches fork_connections, the wiring ledger, or the outbox; nothing is
    wired until the caller runs the existing save-reconcile endpoint. 404 when the
    fork or the version (scoped to that fork) does not exist; 409 when the fork is
    ARCHIVED, the same wording as the loose canvas PUT and the save endpoint.

    Loads the fork row FOR UPDATE (issue #626): without a lock, a save racing this
    restore between its own load and its own commit can overwrite this restore's
    fresh marker with the save's stale, already-cleared copy, silently losing it.
    Holding the row lock from this load through commit serializes against a
    concurrent save's own locked load.

    Runs ONLY the edge pass (``validate_canvas_edges``, R1 review fix on
    2ade362c), never the L3 pass: this endpoint's contract is "the draft stores
    regardless", so it must never make an inventory call or 503 on an unsaved
    draft. ``valid``/``invalid_edges`` are therefore edge-only, unchanged in
    shape and behavior from before ADR 0014.

    A restore takes a place among its page session's canvases like a draft or a save, and
    has the same time limit (``fork_write_order``); a caller that sends no body has neither.
    """
    _check_internal_token(x_internal_token)
    limits = body or ForkRestoreRequest()
    fork = await _load_fork(db, reservation_id, for_update=True)
    _refuse_archived(fork)
    await take_turn(db, fork.id, limits.write_order, limits.apply_by)
    version = await _load_fork_version(db, fork.id, version_id)
    await require_readable_canvas(version.canvas_data, kind="fork_version", row_id=version.id)

    # version.canvas_data was already stripped when that version was written;
    # strip again anyway (cheap, idempotent) since this copies it onto the
    # fork's own draft, a write boundary in its own right.
    # A version from before an instance was drawn, or since it was given up, is stored
    # with the instances the reservation holds now (TOPO-INST-2).
    restored_canvas = await draw_instances(db, fork.id, strip_device_nodes(version.canvas_data))
    fork.canvas_data = restored_canvas
    fork.draft_restored_from_id = version.id
    # Restored over a canvas made from a newer version, it is still the newer one that the
    # person has seen; over an older one, or by a caller that names none, it is this one.
    fork.draft_from_version = max(
        version.version_number, await version_seen(db, fork.id, limits.made_from) or 1
    )
    # Same validation the loose canvas PUT runs, on the same terms: reported, not
    # gated on. This also mirrors that endpoint in appending no version and not
    # touching fork_connections.
    edge_validation = await validate_canvas_edges(restored_canvas, db)
    fork_id = fork.id
    draft_restored_from_id = fork.draft_restored_from_id
    await commit_in_time(db, fork_id, limits.apply_by)

    return ForkRestoreResponse(
        id=fork_id,
        valid=not edge_validation.invalid_edges,
        invalid_edges=edge_validation.invalid_edges,
        draft_restored_from_id=draft_restored_from_id,
    )


@router.put("/{reservation_id}/canvas", response_model=ForkCanvasUpdateResponse)
# Reservations forwards its fork canvas PUT, a large-JSON route, here and adds to it
# (issues #1466, #1484).
@extends_body_limit(lambda: LARGE_JSON_BODY_BYTES + FORWARD_ENVELOPE_BYTES)
async def update_fork_canvas_internal(
    reservation_id: uuid.UUID,
    body: ForkCanvasUpdate,
    x_internal_token: str = Header(..., alias="X-Internal-Token"),
    db: AsyncSession = Depends(get_db),
):
    """Loose draft edit: store the submitted canvas on the fork row only.

    This is the cheap-draft path (issue #25 P3a, ADR 0006 Decision 2). It runs NO
    save-reconcile of fork_connections and appends NO fork_versions row; those belong
    to the save endpoint (phase 2). It reuses the topology route validator to report
    route shape so the editor can flag unreachable edges, but does not gate the draft
    on it: an invalid draft still stores, matching "drafts are cheap". An ARCHIVED
    fork is frozen (Decision 5) and refuses the edit with 409. It never touches
    draft_restored_from_id either way (issue #622): editing a canvas that was just
    restored leaves the marker in place, since the user is still editing the restored
    draft and only a save consumes it.

    Loads the fork row FOR UPDATE (issue #626): this writes canvas_data after a
    plain load same as the other mutators, so it is locked for consistency even
    though it never touches draft_restored_from_id. The canvas stays last-writer-wins
    between two sessions by design; within one, an older canvas is refused, and so is a
    write past its time (``fork_write_order``).

    Runs ONLY the edge pass (``validate_canvas_edges``, R1 review fix on
    2ade362c), never the L3 pass, for the same "the draft stores regardless"
    reason ``restore_fork_version_internal`` documents: no inventory call, no 503,
    on an unsaved draft.
    """
    _check_internal_token(x_internal_token)
    fork = await _load_fork(db, reservation_id, for_update=True)
    _refuse_archived(fork)
    await take_turn(db, fork.id, body.write_order, body.apply_by)
    await _refuse_empty_canvas_over_unreadable_draft(db, fork, body.canvas_data)

    stripped_canvas = await draw_instances(db, fork.id, strip_device_nodes(body.canvas_data))
    fork.canvas_data = stripped_canvas
    fork.draft_from_version = await version_seen(db, fork.id, body.made_from) or 1
    edge_validation = await validate_canvas_edges(stripped_canvas, db)
    fork_id = fork.id
    await commit_in_time(db, fork_id, body.apply_by)

    return ForkCanvasUpdateResponse(
        id=fork_id,
        valid=not edge_validation.invalid_edges,
        invalid_edges=edge_validation.invalid_edges,
    )


@router.post("/{reservation_id}/save", response_model=ForkSaveResponse)
# Reservations forwards its fork save, a large-JSON route, here and adds to it
# (issues #1466, #1484).
@extends_body_limit(lambda: LARGE_JSON_BODY_BYTES + FORWARD_ENVELOPE_BYTES)
async def save_fork_internal(
    reservation_id: uuid.UUID,
    body: ForkSaveRequest,
    x_internal_token: str = Header(..., alias="X-Internal-Token"),
    db: AsyncSession = Depends(get_db),
):
    """Reconcile the fork's wiring against the submitted canvas and append a version.

    The heart of P3a (issue #25, ADR 0006 Decision 3 and 4). Diffs the resolved canvas
    against the fork's stored fork_connections by canonical connection identity and
    applies the delta release-before-build inside one transaction, enforcing
    cross-reservation port claims (409 naming the blocking reservation) and appending
    one fork_versions row. Rolls back wholesale on any failure: never a half-applied
    save. An ARCHIVED fork is frozen (Decision 5) and refuses the save with 409, the
    same wording pattern as the loose canvas PUT.

    Consumes the restore-to-draft marker (issue #622, see restore_fork_version_internal):
    if the fork's draft_restored_from_id is set, the appended fork_versions row carries
    it as its own restored_from_id, and the fork-row marker is cleared in the same
    transaction (see save_fork in fork_save_service.py). A save with no pending restore
    just appends restored_from_id=None as before.

    Loads the fork row FOR UPDATE (issue #626): without a lock, this save can read
    the marker, decide to clear it, and then commit after a concurrent restore has
    set a fresh one, dropping the restore's marker on the floor. The lock is held
    from this load through the final commit inside commit_fork_with_new_version's
    retry loop, serializing against a concurrent restore's own locked load.

    Lock ordering (R3 review fix on 2ade362c): the fork row is loaded WITHOUT
    ``FOR UPDATE`` first, just to check ARCHIVED before doing any real work; the
    canvas is then resolved (``resolve_canvas_wiring``) and, when needed (S5),
    the L3 intent gated (``gate_l3_intent``), BOTH of which can make inventory
    HTTP calls, entirely before any lock is taken. Only after those calls return
    does the fork get re-loaded WITH ``FOR UPDATE`` (re-checking ARCHIVED, since
    the fork's status could have changed in the gap) and handed to ``save_fork``
    along with the already-resolved wiring and already-gated intent, so the
    version-allocation retry loop's reapply covers only the set arithmetic,
    never a second resolve, gate, or inventory round trip while the row is
    locked. The locked re-load passes ``refresh=True`` (S1 review fix, round 2):
    without it, SQLAlchemy's identity map hands back the FIRST load's stale
    column values even though the ``FOR UPDATE`` genuinely re-reads and locks
    the row, so a concurrent archive or restore committed in the gap would be
    invisible to the ARCHIVED re-check and the restore-marker read alike.

    Membership is checked BEFORE the gate (S3 review fix, round 2): a canvas
    naming a device outside the reservation is refused with 409
    ``fork_device_not_member`` and no inventory lookup at all, rather than
    paying for (and potentially leaking a reason through) an L3 validation call
    against a device this reservation has no business naming. Such a canvas made for an
    older device set is refused with 409 ``fork_device_set_changed`` instead. ``save_fork``'s
    own ``reconcile()`` still runs the same check again on every version-race
    retry, since the retry reapplies against freshly-read state.

    The canvas is parsed exactly ONCE, via ``l3_intent.walk_l3_nodes`` (S10
    review fix, round 2): a malformed node 422s immediately (no validation call,
    no inventory call), and the well-formed candidates feed both the merged
    ``intended_routes`` (for the reconcile) and, when needed, ``gate_l3_intent``
    (for validation), so the canvas's ``data.l3`` is never re-parsed.

    The L3 validation pass (and its inventory calls) runs ONLY when the intent
    actually changed (S5 review fix, round 2): ``l3_intent_changed`` compares
    the parsed intent against the fork's EXISTING ``ForkL3Route`` rows (route-key
    sets per device) before any lock is taken; when they match, no
    ``resolve_canvas_wiring``-derived touched-device set is even needed for L3
    purposes and the routing pass makes no inventory call. See ADR 0014's
    phase 1 review-fixes amendment for the accepted consequence. Path choice
    itself still reads device types from inventory when links of two device pairs
    meet on one cable, and answers 503 when inventory cannot (TOPO-PCHOICE-4).

    A canvas with an edge BB-PATH-3 leaves with no path (every cable path it has
    needs a Layer 1 cable a link between another device pair already uses) is
    refused with 409 ``{"error": "fork_links_unwireable", "message",
    "invalid_edges"}`` before any lock is taken, each entry in validation's form with
    reason ``layer1_path_taken`` (TOPO-PCHOICE-4).
    """
    _check_internal_token(x_internal_token)
    fork = await _load_fork(db, reservation_id)
    _refuse_archived(fork)
    # Judged before the lock, against the draft and the latest saved version as
    # this request reads them, as the fork read an editor opened judged them.
    await _refuse_empty_canvas_over_unreadable_draft(db, fork, body.canvas_data)

    # Reduce every device node's `data.device` to the allowlist before anything
    # downstream (membership check, L3 parse, wiring resolve, the eventual
    # write) ever sees the submitted canvas.
    stripped_canvas = strip_device_nodes(body.canvas_data)

    member_device_ids = set(body.member_device_ids)
    await assert_endpoints_are_members_of_the_newest_set(
        db, stripped_canvas, member_device_ids, reservation_id, body.device_set_number
    )

    candidates, malformed = walk_l3_nodes(stripped_canvas)
    if malformed:
        _node_id, _device_id, exc = malformed[0]
        raise HTTPException(
            status_code=422,
            detail={
                "error": "l3_intent_malformed",
                "node_id": exc.node_id,
                "message": exc.message,
            },
        )
    intended_routes = merge_candidates_by_device(candidates)

    # BB-PATH-5: path choice, the routing check, and the locked reconcile run again,
    # from path choice, when the reconcile finds that what path choice read changed
    # before the claim check (``RestartPathChoice``), at most PATH_CHOICE_ATTEMPTS
    # times; the routing check always runs before the fork row lock.
    for attempt in range(1, PATH_CHOICE_ATTEMPTS + 1):
        graph, path_context = await load_fork_path_inputs(db, fork.id, stripped_canvas)
        wiring_resolution = await resolve_canvas_wiring(
            db,
            stripped_canvas,
            graph=graph,
            context=path_context,
            unavailable_detail=SAVE_DEVICE_TYPES_UNAVAILABLE_DETAIL,
        )
        _refuse_unwireable(wiring_resolution.unwireable_edges)

        validated_config_version_ids: dict[uuid.UUID, uuid.UUID | None] = {}
        if intended_routes:
            existing_l3_rows = (
                (await db.execute(select(ForkL3Route).where(ForkL3Route.fork_id == fork.id)))
                .scalars()
                .all()
            )
            if l3_intent_changed(existing_l3_rows, intended_routes):
                touched_devices = touched_devices_from_specs(wiring_resolution.specs)
                validated_config_version_ids = await gate_l3_intent(
                    candidates,
                    touched_devices,
                    wired_ports_from_specs(wiring_resolution.specs),
                )

        fork = await _load_fork(db, reservation_id, for_update=True, refresh=True)
        _refuse_archived(fork)

        try:
            result = await save_fork(
                db,
                fork,
                canvas_data=stripped_canvas,
                member_device_ids=member_device_ids,
                wiring_resolution=wiring_resolution,
                intended_routes=intended_routes,
                validated_config_version_ids=validated_config_version_ids,
                created_by=body.created_by or "system",
                context=path_context,
                write_order=body.write_order,
                apply_by=body.apply_by,
                device_set_number=body.device_set_number,
                made_from=body.made_from,
            )
            break
        except RestartPathChoice as restart:
            await db.rollback()
            if attempt == PATH_CHOICE_ATTEMPTS:
                raise restart.refusal from None
            fork = await _load_fork(db, reservation_id, refresh=True)
            _refuse_archived(fork)

    return ForkSaveResponse(
        fork_id=result.fork_id,
        version_number=result.version_number,
        released=[_to_delta(spec) for spec in result.released],
        built=[_to_delta(spec) for spec in result.built],
        unchanged_count=result.unchanged_count,
        element_attachments_skipped=result.element_attachments_skipped,
        l3_routes_built=result.l3_routes_built,
        l3_routes_released=result.l3_routes_released,
        constrained_edges_skipped=[
            SkippedConstrainedEdgeResponse(
                edge_id=skipped.edge_id,
                source_device_id=skipped.source_device_id,
                target_device_id=skipped.target_device_id,
                source_port_name=skipped.source_port_name,
                target_port_name=skipped.target_port_name,
            )
            for skipped in result.constrained_edges_skipped
        ],
    )


@router.post("/{reservation_id}/validate", response_model=TopologyValidationResponse)
async def validate_fork_internal(
    reservation_id: uuid.UUID,
    body: ForkValidateRequest,
    x_internal_token: str = Header(..., alias="X-Internal-Token"),
    db: AsyncSession = Depends(get_db),
):
    """Judge the fork's saved wiring for the device set its reservation is about to hold
    (issue #2240, TOPO-FORK-26).

    Reservations asks this on a device-set PATCH of an ACTIVE reservation, where the
    fork and not the parent topology decides the wiring. 404 when the reservation has no
    fork, which is how the caller learns that the parent still decides; 409 when the
    latest saved canvas does not have the shape. Read-only, whatever the fork's status:
    the canvas is the latest version's, the one the wiring rows were reconciled to,
    never the draft. See ``validate_fork_wiring`` for what is judged.
    """
    _check_internal_token(x_internal_token)
    fork = await _load_fork(db, reservation_id)
    latest = await _latest_fork_version(db, fork)
    canvas = None
    if latest is not None:
        canvas = await require_readable_canvas(
            latest.canvas_data, kind="fork_version", row_id=latest.id
        )
    rows = (
        (await db.execute(select(ForkConnection).where(ForkConnection.fork_id == fork.id)))
        .scalars()
        .all()
    )
    lines = await _fork_lines(db, latest, rows)
    return await validate_fork_wiring(
        canvas, set(lines.paths or {}), set(body.member_device_ids), db
    )


@router.put("/{reservation_id}/device-set", status_code=status.HTTP_204_NO_CONTENT)
async def tell_device_set_internal(
    reservation_id: uuid.UUID,
    body: DeviceSetTold,
    x_internal_token: str = Header(..., alias="X-Internal-Token"),
    db: AsyncSession = Depends(get_db),
):
    """Take the number of the device set an edit of the reservation is about to commit
    (TOPO-ORDER-3). From this answer on, no call made for an earlier set changes the
    reservation's fork, whether it has one yet or not. 409 ``fork_device_set_changed`` when
    a higher number was told already.
    """
    _check_internal_token(x_internal_token)
    await take_device_set(db, reservation_id, body.device_set_number)
    await db.commit()


@router.post("/{reservation_id}/prune-devices", response_model=ForkPruneResponse)
async def prune_fork_devices_internal(
    reservation_id: uuid.UUID,
    body: ForkPruneRequest,
    x_internal_token: str = Header(..., alias="X-Internal-Token"),
    db: AsyncSession = Depends(get_db),
):
    """Release removed devices' wiring from the fork's saved intended set (issue #459).

    The device-set PATCH's REMOVE half (ADR 0009 Decision 6): reservations calls this
    when devices leave an ACTIVE reservation. Unlike the save endpoint this never
    reads the draft canvas as wiring intent: the release is computed from
    fork_connections plus the last SAVED version's lines, the draft is only scrubbed of the
    removed devices (all other draft edits survive un-built), and the appended
    version snapshots the pruned SAVED canvas, never the draft. A pure release builds
    nothing, so no port-claim 409 is possible (issue #462): a 409 is an ARCHIVED fork,
    whose release the terminal teardown owns, or a refused number (below). Idempotent: a
    replay releases nothing and reports changed false with no version appended (see
    ``prune_fork_devices`` for the one prune that appends a version with no release).

    Carries the number of the device set its devices were judged against; a number lower
    than the highest cabling was told answers 409 ``fork_device_set_changed`` and changes
    nothing (TOPO-ORDER-3, TOPO-PRUNE-5).

    Loads the fork row FOR UPDATE (issue #626): this appends a fork_versions row
    through the same commit_fork_with_new_version retry loop as save, so an
    unlocked prune racing a locked save could still force save into a
    version-conflict retry; the retry rolls back, which gives up the lock, and takes it
    again to reapply save's own captured field values, so a concurrent restore could
    land in between and lose its marker. Locking every writer that can append a
    fork_versions row removes the only source of that retry for a shared fork, so
    the retry path is effectively unreachable here in normal operation.
    """
    _check_internal_token(x_internal_token)
    fork = await _load_fork(db, reservation_id, for_update=True)
    _refuse_archived(fork)

    result = await prune_fork_devices(db, fork, body.device_ids, body.device_set_number)

    return ForkPruneResponse(
        fork_id=result.fork_id,
        version_number=result.version_number,
        changed=result.changed,
        released=[_to_delta(spec) for spec in result.released],
    )


@router.post("/{reservation_id}/archive", response_model=None)
async def archive_fork_internal(
    reservation_id: uuid.UUID,
    x_internal_token: str = Header(..., alias="X-Internal-Token"),
    db: AsyncSession = Depends(get_db),
) -> Response | ForkArchiveResponse:
    """Freeze the fork as the immutable as-built record (issue #25 P3a, Decision 5).

    Flips status to ARCHIVED, the first actual use of ForkStatus_ARCHIVED, retaining
    all fork_connections and fork_versions read-only; every mutating endpoint then
    refuses the fork with 409. Appends no version: the as-built truth is the last saved
    state, and an unsaved draft was never built. Idempotent: archiving an already
    ARCHIVED fork returns 200 with the existing state, and archiving a nonexistent fork
    returns 204 (nothing to freeze), so a best-effort teardown call is safe to retry.
    """
    _check_internal_token(x_internal_token)
    fork = (
        await db.execute(
            select(ReservationFork).where(ReservationFork.reservation_id == reservation_id)
        )
    ).scalar_one_or_none()
    if fork is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    if fork.status != ForkStatus_ARCHIVED:
        fork.status = ForkStatus_ARCHIVED
        # The UPDATE first: it waits for a write that holds the row, whose mark the
        # delete then sees. No later write is taken.
        await db.flush()
        await forget_marks(db, fork.id)
        await db.commit()

    return ForkArchiveResponse(
        fork_id=fork.id,
        reservation_id=fork.reservation_id,
        status=fork.status,
    )
