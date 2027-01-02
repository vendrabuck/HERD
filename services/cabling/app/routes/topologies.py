import copy
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from herd_common.column_text import ColumnText
from herd_common.internal_auth import internal_token_matches
from herd_common.validation_errors import LARGE_JSON_BODY_BYTES, extends_body_limit
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.dependencies import get_current_user_payload
from app.models.topology import Topology, TopologyVersion
from app.schemas.topology import (
    PaginatedTopologyResponse,
    StoredTopologyValidationResponse,
    TopologyClone,
    TopologyCreate,
    TopologyDetail,
    TopologyStoredResponse,
    TopologyUpdate,
    TopologyValidationResponse,
)
from app.services.canvas_nodes import (
    canvas_save_changed,
    redact_invisible_device_nodes,
    strip_device_nodes,
)
from app.services.canvas_shape import require_readable_canvas
from app.services.reservation_guard import (
    assert_topology_deletable,
    blocking_reservations_for_caller,
    find_blocking_reservations,
)
from app.services.topology_validation import run_full_topology_validation
from app.services.version_service import (
    TopologySaveRefused,
    commit_topology_save,
    hold_topology_for_delete,
    read_stored_topology,
    read_topology_version,
    topology_stays_stored,
)
from app.services.visible_devices import resolve_caller_visibility

router = APIRouter(prefix="/topologies", tags=["topologies"])

# Issue #1813 (TOPO-EDIT-7): the two refusals of the save precondition. Both carry a
# machine-readable `error`, which the edit lock's 409 (TOPO-EDIT-4) never has, and
# no canvas content.
TOPOLOGY_CHANGED_MESSAGE = (
    "The topology was changed after this canvas was read; read it again, "
    "or save again naming the current revision to replace it"
)
REVISION_REQUIRED_MESSAGE = (
    "This topology already has a canvas; send expected_revision, "
    "the revision the canvas was read at, to replace it"
)


def _topology_changed(current_revision: int) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "error": "topology_changed",
            "message": TOPOLOGY_CHANGED_MESSAGE,
            "current_revision": current_revision,
        },
    )


def _revision_required() -> HTTPException:
    return HTTPException(
        status_code=428,
        detail={"error": "revision_required", "message": REVISION_REQUIRED_MESSAGE},
    )


async def _unreadable_topology_answer(topology: Topology) -> JSONResponse | None:
    """The 409 of a topology whose stored canvas cannot be read (TOPO-SHAPE-6), or None
    when it can be. The body is the shared ``{"detail": STORED_CANVAS_UNREADABLE_DETAIL}``
    plus ``current_revision``, the row's revision: the single read answers this 409
    instead of the topology, so this is where the owner reads the revision a repairing
    canvas save names (TOPO-EDIT-7, issue #1813)."""
    try:
        await require_readable_canvas(topology.canvas_data, kind="topology", row_id=topology.id)
    except HTTPException as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail, "current_revision": topology.revision},
        )
    return None


# Topologies list controls (issue #958), the same shape as the reservations
# list's sort_by/sort_dir (issue #844): module-level Literal allowlists, so an
# unrecognized value is a 422 from FastAPI's validation instead of a silent
# no-op, and the OpenAPI schema carries each set as an enum.
TopologySortField = Literal["name", "owner_name", "created_at", "updated_at"]
TopologySortDir = Literal["asc", "desc"]
TopologyOwnerFilter = Literal["mine", "all"]
# The most topology ids one list read may name (issue #2140): a page of the
# Reservations list asks for the names of its rows' topologies in one read.
TOPOLOGY_LIST_MAX_IDS = 100

_SORTABLE_COLUMNS = {
    "name": Topology.name,
    "owner_name": Topology.owner_name,
    "created_at": Topology.created_at,
    "updated_at": Topology.updated_at,
}
_TEXT_SORT_FIELDS = frozenset({"name", "owner_name"})


def _topology_order_by(sort_by: str, sort_dir: str, dialect_name: str):
    """Build the ORDER BY for the topologies list, identical on every dialect.

    Text fields sort case-insensitively by ``lower(coalesce(column, ''))``:
    - coalesce, because owner_name is nullable and the two dialects place a NULL
      at opposite ends (Postgres treats it as the largest value, SQLite as the
      smallest); an empty owner then sorts first ascending on both.
    - lower plus the byte-order "C" collation on Postgres, because the database
      default collation decides text order there and differs per deployment
      (the gate stack's en_US.utf8 orders "B" before "a"); SQLite's default
      BINARY collation is already byte order. Pinned on a real Postgres by
      tests/test_topology_list_order_live_pg.py.
    Every ordering ends with an id tiebreak (ascending, whatever the primary
    direction), so rows that tie on the primary key keep one stable order across
    pages.
    """
    column = _SORTABLE_COLUMNS[sort_by]
    if sort_by in _TEXT_SORT_FIELDS:
        column = func.lower(func.coalesce(column, ""))
        if dialect_name == "postgresql":
            column = column.collate("C")
    primary = column.asc() if sort_dir == "asc" else column.desc()
    return primary, Topology.id


@router.get("", response_model=PaginatedTopologyResponse)
async def list_topologies(
    skip: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    search: Annotated[
        ColumnText | None,
        Query(
            max_length=255,
            description=(
                "Case-insensitive substring match on the topology name. Blank means no filter."
            ),
        ),
    ] = None,
    owner: Annotated[
        TopologyOwnerFilter,
        Query(description="mine: only topologies the caller created. all (default): every one."),
    ] = "all",
    sort_by: Annotated[
        TopologySortField,
        Query(
            description=(
                "Field to sort by. Defaults to updated_at, the previous fixed ordering. "
                "Text fields sort case-insensitively. Tiebroken by id for stable pagination."
            ),
        ),
    ] = "updated_at",
    sort_dir: Annotated[
        TopologySortDir,
        Query(description="Sort direction. Defaults to desc (most recently updated first)."),
    ] = "desc",
    ids: Annotated[
        list[uuid.UUID] | None,
        Query(
            alias="id",
            max_length=TOPOLOGY_LIST_MAX_IDS,
            description=(
                "Only topologies with one of these ids, given as repeated id parameters "
                "(at most 100). An id with no topology is left out of the answer."
            ),
        ),
    ] = None,
    payload: dict = Depends(get_current_user_payload),
    db: AsyncSession = Depends(get_db),
):
    # Every role reads every topology (docs/ROLES.md), so the filters narrow the
    # list and never widen it; total is counted over the same filtered set.
    conditions = []
    term = (search or "").strip()
    if term:
        conditions.append(Topology.name.icontains(term, autoescape=True))
    if owner == "mine":
        conditions.append(Topology.created_by == uuid.UUID(payload["sub"]))
    if ids:
        conditions.append(Topology.id.in_(set(ids)))

    count_query = select(func.count()).select_from(Topology).where(*conditions)
    total = (await db.execute(count_query)).scalar() or 0

    order_by = _topology_order_by(sort_by, sort_dir, db.get_bind().dialect.name)
    result = await db.execute(
        select(Topology).where(*conditions).order_by(*order_by).offset(skip).limit(limit)
    )
    topologies = result.scalars().all()
    return PaginatedTopologyResponse(
        items=list(topologies),
        total=total,
        skip=skip,
        limit=limit,
    )


@router.post("", response_model=TopologyDetail, status_code=status.HTTP_201_CREATED)
async def create_topology(
    body: TopologyCreate,
    payload: dict = Depends(get_current_user_payload),
    db: AsyncSession = Depends(get_db),
):
    topology = Topology(
        name=body.name,
        created_by=uuid.UUID(payload["sub"]),
        owner_name=payload.get("username", ""),
        canvas_data=None,
    )
    db.add(topology)
    await db.commit()
    await db.refresh(topology)
    return topology


@router.get("/{topology_id}", response_model=TopologyDetail)
async def get_topology(
    topology_id: uuid.UUID,
    payload: dict = Depends(get_current_user_payload),
    db: AsyncSession = Depends(get_db),
):
    topology = await db.get(Topology, topology_id)
    if not topology:
        raise HTTPException(status_code=404, detail="Topology not found")
    # A stored canvas without the shape every reader assumes is answered with the
    # fixed 409 (canvas_shape.require_readable_canvas, TOPO-SHAPE-6), carrying the
    # revision a repairing save names.
    if (unreadable := await _unreadable_topology_answer(topology)) is not None:
        return unreadable
    # Read-side strip (belt and braces): the write side already reduces a
    # device node's data.device to the allowlist before a row is stored, but a
    # stack that upgraded images without running `make migrate` (the missed
    # migration is a logged warning, not a boot failure, per the migration
    # lifecycle notes) could still be serving a pre-fix row. Build the
    # response model explicitly and overwrite its canvas_data rather than
    # mutate the ORM object: this must never re-persist what it strips.
    detail = TopologyDetail.model_validate(topology)
    detail.canvas_data = strip_device_nodes(detail.canvas_data)
    return detail


@router.put("/{topology_id}", response_model=TopologyDetail)
# A canvas save: a large JSON body (issue #1484).
@extends_body_limit(lambda: LARGE_JSON_BODY_BYTES)
async def update_topology(
    topology_id: uuid.UUID,
    body: TopologyUpdate,
    request: Request,
    payload: dict = Depends(get_current_user_payload),
    db: AsyncSession = Depends(get_db),
):
    topology = await db.get(Topology, topology_id)
    if not topology:
        raise HTTPException(status_code=404, detail="Topology not found")

    # Only creator or admin can update
    user_role = payload.get("role", "user")
    is_admin = user_role in ("admin", "superadmin")
    if str(topology.created_by) != payload["sub"] and not is_admin:
        raise HTTPException(status_code=403, detail="Not authorized to update this topology")
    if body.canvas_data is None:
        # The answer carries the stored canvas, so an update that keeps a stored
        # canvas which fails the shape check is refused; one that sends a canvas
        # replaces it, which is how its owner repairs it.
        if (unreadable := await _unreadable_topology_answer(topology)) is not None:
            return unreadable
    # The save precondition (issue #1813, TOPO-EDIT-7), checked before the edit lock
    # asks reservations; the same condition is judged again by the write itself.
    if body.expected_revision is not None:
        if topology.revision != body.expected_revision:
            raise _topology_changed(topology.revision)
    elif body.canvas_data is not None and topology.canvas_data is not None:
        raise _revision_required()

    # Reduce a device node's `data.device` to the allowlist before it ever
    # reaches a comparison or a write: canvas_changed must judge the stripped
    # shape against the already-stripped stored canvas, and the stripped value
    # is what gets persisted below and into the version snapshot.
    stripped_canvas_data = (
        None if body.canvas_data is None else strip_device_nodes(body.canvas_data)
    )
    # "Changed" is judged on the save projection (issue #1658): a canvas that
    # differs from the stored one only in what the editor derives on load (a
    # device's name and status from inventory, a line's path status, React
    # Flow's view state, the layer tool) appends no version and never consults
    # the edit lock. It is still written below, so the stored names and
    # statuses stay current.
    canvas_changed = stripped_canvas_data is not None and canvas_save_changed(
        stripped_canvas_data, topology.canvas_data
    )

    # Reservation-scoped lock: a topology with a live reservation may only have
    # its wiring changed by the reservation owner (or an admin). This is what
    # makes "edit the running reservation's topology" safe: the owner editing
    # their own live reservation is allowed and flows through to provisioning,
    # while an unrelated user cannot mutate wiring out from under an active
    # reservation. Name/description-only edits do not touch the live wiring, so
    # they are not gated. The guard fails open if the reservations service is
    # unreachable (see find_blocking_reservations).
    if canvas_changed:
        authorization = request.headers.get("authorization", "")
        token = authorization.removeprefix("Bearer ").strip() if authorization else ""
        if token and not is_admin:
            blocking = await find_blocking_reservations(topology_id)
            others = [b for b in blocking if str(b.get("user_id") or "") != payload["sub"]]
            if others:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": (
                            "Topology is in use by an active reservation owned by "
                            "another user; editing its wiring is blocked"
                        ),
                        "reservations": await blocking_reservations_for_caller(
                            others, payload, authorization
                        ),
                    },
                )

    values: dict = {"modified_by": uuid.UUID(payload["sub"])}
    if body.name is not None:
        values["name"] = body.name
    if stripped_canvas_data is not None:
        values["canvas_data"] = stripped_canvas_data

    snapshot = None
    if canvas_changed:
        # version_number is allocated as max+1 under a unique constraint; serialize
        # against concurrent writers with a bounded retry loop rather than risking a
        # raw IntegrityError 500 (see commit_topology_save).
        snapshot = TopologyVersion(
            topology_id=topology.id,
            canvas_data=stripped_canvas_data,
            name=body.name if body.name is not None else topology.name,
            description=body.description,
            created_by=uuid.UUID(payload["sub"]),
            author_name=payload.get("username", ""),
        )
    try:
        # The precondition is judged again here, in the UPDATE itself, so a writer
        # that committed after the check above (the edit lock's call to
        # reservations runs in between) is still refused (TOPO-EDIT-7).
        await commit_topology_save(
            db,
            topology.id,
            values,
            expected_revision=body.expected_revision,
            snapshot=snapshot,
        )
    except TopologySaveRefused:
        await db.rollback()
        current = (
            await db.execute(select(Topology.revision).where(Topology.id == topology_id))
        ).scalar_one_or_none()
        if current is None:
            raise HTTPException(status_code=404, detail="Topology not found") from None
        if body.expected_revision is not None:
            raise _topology_changed(current) from None
        raise _revision_required() from None
    await db.refresh(topology)
    return topology


@router.post(
    "/{topology_id}/clone",
    response_model=TopologyDetail,
    status_code=status.HTTP_201_CREATED,
)
async def clone_topology(
    topology_id: uuid.UUID,
    body: TopologyClone,
    payload: dict = Depends(get_current_user_payload),
    db: AsyncSession = Depends(get_db),
):
    source = await db.get(Topology, topology_id)
    if not source:
        raise HTTPException(status_code=404, detail="Topology not found")
    await require_readable_canvas(source.canvas_data, kind="topology", row_id=source.id)

    # source.canvas_data was already stripped when it was written; strip again
    # here anyway (cheap and idempotent) rather than trust that invariant across
    # a clone, which is a fresh write boundary of its own.
    cloned_canvas = (
        None
        if source.canvas_data is None
        else strip_device_nodes(copy.deepcopy(source.canvas_data))
    )

    clone = Topology(
        name=body.name,
        created_by=uuid.UUID(payload["sub"]),
        owner_name=payload.get("username", ""),
        canvas_data=cloned_canvas,
    )
    db.add(clone)
    await db.flush()

    snapshot = TopologyVersion(
        topology_id=clone.id,
        version_number=1,
        canvas_data=cloned_canvas,
        name=clone.name,
        description=f"Cloned from {source.name}",
        created_by=uuid.UUID(payload["sub"]),
        author_name=payload.get("username", ""),
    )
    db.add(snapshot)

    await db.commit()
    await db.refresh(clone)
    return clone


@router.post("/{topology_id}/validate/internal", response_model=StoredTopologyValidationResponse)
async def validate_topology_internal(
    topology_id: uuid.UUID,
    l3: bool = Query(True),
    version_id: uuid.UUID | None = None,
    x_internal_token: str = Header(..., alias="X-Internal-Token"),
    db: AsyncSession = Depends(get_db),
):
    """Service-to-service validate; X-Internal-Token only.

    Reservations calls this during create to gate bookings against topologies
    with unreachable edges. The booking user does not necessarily own the
    topology being reserved, so JWT-forward against the public /validate
    endpoint would 403 on the creator-or-admin check.

    ``l3=0`` (R11 review fix, ADR 0014 phase 1, issue #34) skips the L3 routing
    -intent pass entirely: no ``resolve_canvas_wiring`` call, no inventory call,
    ``invalid_routes`` empty. Reservations' device-set PATCH of a reservation with no
    fork yet, a PENDING one or an ACTIVE one whose fork is still to be made
    (RES-PATCH-8), passes this, since a device-set edit judges only
    physical connectivity for the revised membership; the topology's routing
    intent was already judged at create time.

    The answer says which stored state it judged: ``revision`` and ``version_id`` are read
    with the canvas, by one statement (TOPO-VAL-16).

    ``version_id`` names a version to judge in place of what the topology holds now: the
    one a reservation with no fork yet will have its fork made from (RES-PATCH-8). A version
    the topology does not have is a 404.
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    if version_id is None:
        stored = await read_stored_topology(db, topology_id)
    else:
        stored = await read_topology_version(db, topology_id, version_id)
    if stored is None:
        raise HTTPException(status_code=404, detail="Topology not found")
    await require_readable_canvas(stored.canvas_data, kind="topology", row_id=topology_id)
    judged = await run_full_topology_validation(stored.canvas_data, db, check_routes=l3)
    return StoredTopologyValidationResponse(
        **dict(judged),
        name=stored.name,
        revision=stored.revision,
        version_id=stored.version_id,
    )


@router.get("/{topology_id}/stored/internal", response_model=TopologyStoredResponse)
async def read_topology_is_stored(
    topology_id: uuid.UUID,
    x_internal_token: str = Header(..., alias="X-Internal-Token"),
    db: AsyncSession = Depends(get_db),
):
    """Service-to-service, X-Internal-Token only: whether the topology is there to stay for a
    reservation that names it and is stored already (TOPO-DEL-5).

    A delete under way is waited for. So the answer is final: a delete that asks reservations
    after this one finds the reservation and is refused (TOPO-DEL-2).
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    if not await topology_stays_stored(db, topology_id):
        raise HTTPException(status_code=404, detail="Topology not found")
    return TopologyStoredResponse(topology_id=topology_id)


@router.post("/{topology_id}/validate", response_model=TopologyValidationResponse)
async def validate_topology(
    topology_id: uuid.UUID,
    payload: dict = Depends(get_current_user_payload),
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """User-facing validate: returns invalid edges for the topology editor.

    RBAC: validation reveals which device pairs lack physical paths, so it is
    restricted to the topology creator or admins. Service-to-service callers
    use /validate/internal instead.

    Issue #763: for a NON-ADMIN caller the canvas is first redacted to the
    devices that caller can see. A canvas may name any device uuid, and this
    route answers, per named device, whether it is physically reachable and
    (since ADR 0014 phase 1) whether it is a Layer 3 switch, which interfaces
    it has, and which subnets those interfaces carry: a config-content oracle
    for gear outside the caller's device-group visibility. A node naming a
    hidden device is therefore reported through the EXISTING ``missing_device``
    reason, indistinguishable from a node whose device reference resolves to
    nothing, and it is excluded from the edge pass and the L3 pass exactly as
    such a node already is. Admins are never filtered and never trigger the
    inventory lookup. The visibility lookup fails CLOSED (503): an
    unverifiable answer must not degrade into an unfiltered one.
    """
    topology = await db.get(Topology, topology_id)
    if not topology:
        raise HTTPException(status_code=404, detail="Topology not found")

    user_role = payload.get("role", "user")
    if str(topology.created_by) != payload["sub"] and user_role not in ("admin", "superadmin"):
        raise HTTPException(status_code=403, detail="Not authorized to validate this topology")
    await require_readable_canvas(topology.canvas_data, kind="topology", row_id=topology.id)

    visible_ids = await resolve_caller_visibility(
        payload,
        authorization,
        unavailable_detail=(
            "Could not verify device visibility; the topology was not validated. Retry the request."
        ),
    )
    canvas = topology.canvas_data
    if visible_ids is not None:
        canvas = redact_invisible_device_nodes(canvas, visible_ids)

    return await run_full_topology_validation(canvas, db)


@router.delete("/{topology_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_topology(
    topology_id: uuid.UUID,
    payload: dict = Depends(get_current_user_payload),
    db: AsyncSession = Depends(get_db),
):
    topology = await db.get(Topology, topology_id)
    if not topology:
        raise HTTPException(status_code=404, detail="Topology not found")

    # Only creator or admin can delete
    user_role = payload.get("role", "user")
    if str(topology.created_by) != payload["sub"] and user_role not in ("admin", "superadmin"):
        raise HTTPException(status_code=403, detail="Not authorized to delete this topology")

    # Issue #977: refuse while a live reservation references the topology (409
    # topology_in_use; 503 when reservations cannot answer). Runs after the 404
    # and the 403 so an unauthorized caller learns nothing about reservations.
    # The row is held from before the question until the delete commits or is refused, so a
    # reservation stored after the answer learns from `read_topology_is_stored` which of the
    # two it was (TOPO-DEL-4).
    if not await hold_topology_for_delete(db, topology_id):
        raise HTTPException(status_code=404, detail="Topology not found")
    try:
        await assert_topology_deletable(topology_id)
    except HTTPException:
        await db.rollback()
        raise

    await db.delete(topology)
    await db.commit()
