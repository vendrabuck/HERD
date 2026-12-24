import asyncio
import logging
import uuid

from fastapi import HTTPException
from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.connection import SHARING_SHARED, Connection
from app.schemas.connection import (
    ConnectionBulkReport,
    ConnectionBulkRowResult,
    ConnectionCreate,
    ConnectionResponse,
)
from app.services.device_group_guard import (
    DeviceGroupsUnreadableError,
    DeviceNotFoundError,
    fetch_device_group_ids,
)
from app.services.link_sharing import (
    CHAIN_CHANGED_MESSAGE,
    apply_sharing,
    check_delete,
    check_new_exclusive_cables,
)

logger = logging.getLogger(__name__)


class _NotFoundMarker:
    """Sentinel cached in GroupCache for a device inventory confirmed does not exist.

    Earlier this cached and re-raised the SAME DeviceNotFoundError instance
    for every row that referenced the device. Re-raising one exception object
    repeatedly mutates its shared __traceback__ (each re-raise appends the
    new frame), so a device referenced by hundreds of bulk rows accumulated
    an unreadable, ever-growing traceback in the logs. This marker is only
    ever compared by identity; _cached_fetch_group_ids raises a fresh
    DeviceNotFoundError at each use site instead.
    """


_DEVICE_NOT_FOUND = _NotFoundMarker()

# Per-request/per-batch memoization of fetch_device_group_ids results, keyed by
# device id. A cached _DEVICE_NOT_FOUND marker means a fresh DeviceNotFoundError
# is raised at each use; a cached None or set is returned as-is. This lets a
# batch of many rows sharing a small set of devices pay for each device's
# inventory lookup once instead of once per row. See create_connections_bulk.
GroupCache = dict[uuid.UUID, set[str] | None | _NotFoundMarker]

BULK_SHARED_REFUSAL = "A shared connection cannot be created in bulk; create it on its own"


async def _cached_fetch_group_ids(
    device_id: uuid.UUID, bearer_token: str, cache: GroupCache
) -> set[str] | None:
    """Look up one device's group ids through the shared cache.

    A cache hit never makes an HTTP call. The single-create path builds this
    cache lazily (a miss triggers a real fetch here), so the two lookups in
    one row still get memoized against each other. The bulk path pre-resolves
    the whole cache up front (see _resolve_group_cache_for_batch) before the
    validation loop runs, so during that loop this function only ever hits
    the cache branch below and issues no HTTP calls of its own.
    """
    if device_id in cache:
        cached = cache[device_id]
        if cached is _DEVICE_NOT_FOUND:
            raise DeviceNotFoundError(device_id)
        return cached  # type: ignore[return-value]
    try:
        result = await fetch_device_group_ids(device_id, bearer_token)
    except DeviceNotFoundError:
        cache[device_id] = _DEVICE_NOT_FOUND
        raise
    cache[device_id] = result
    return result


async def _resolve_group_cache_for_batch(
    items: list[ConnectionCreate], bearer_token: str
) -> GroupCache:
    """Resolve every distinct device id referenced in a bulk batch, concurrently.

    One fetch_device_group_ids call per distinct device id (not per row, not
    per side), run together with asyncio.gather(return_exceptions=True) so
    one slow or failing lookup cannot cancel or serialize behind the others.
    A worst-case 200-row batch of all-distinct devices used to make up to 400
    sequential calls at a 5s timeout each; this makes at most 400 calls
    concurrently instead.

    The caller (create_connections_bulk) treats a resolved None anywhere in
    the returned cache as fail-CLOSED for the whole batch: unlike the
    single-create path, which stays fail-open on a failed call, a bulk write is a larger
    deliberate action, so refusing it costs the admin one retry, versus
    silently creating up to 200 cables that violate the device-group policy
    because one transient inventory blip suppressed the boundary check for
    every remaining row. This mirrors the fail-closed fork fetch from issue
    #460, and 503 is the codebase's existing status for a fail-closed
    upstream dependency (see inventory's device-delete guard).
    """
    device_ids = sorted(
        {item.device_a_id for item in items} | {item.device_b_id for item in items},
        key=str,
    )
    results = await asyncio.gather(
        *(fetch_device_group_ids(device_id, bearer_token) for device_id in device_ids),
        return_exceptions=True,
    )
    cache: GroupCache = {}
    for device_id, result in zip(device_ids, results, strict=True):
        if isinstance(result, DeviceNotFoundError):
            cache[device_id] = _DEVICE_NOT_FOUND
        elif isinstance(result, DeviceGroupsUnreadableError):
            # Already logged by its reason; unverifiable, so the batch is the 503.
            cache[device_id] = None
        elif isinstance(result, BaseException):
            # fetch_device_group_ids already swallows transport/non-404 errors
            # internally and returns None; a BaseException surfacing here
            # (e.g. asyncio-level) is treated the same way: unverifiable, not
            # confirmed-gone.
            logger.warning(
                "device_group_guard_unexpected_error",
                extra={"device_id": str(device_id), "error": type(result).__name__},
            )
            cache[device_id] = None
        else:
            cache[device_id] = result
    return cache


async def _enforce_device_group_boundary(
    body: ConnectionCreate,
    bearer_token: str | None,
    group_cache: GroupCache | None = None,
) -> None:
    """Reject cabling two devices whose device-group sets are disjoint.

    Allows the connection when either device is ungrouped (no boundary to
    enforce) or shares at least one group. Fail-open if inventory cannot be
    reached or answers an error, so an inventory hiccup does not block admin
    cabling. A group list that came in a body that cannot be used is a 503 and
    nothing is created (TOPO-BOUND-3). A device
    that inventory confirms does not exist (404) is always a hard reject on
    this path: existence, unlike group membership, is not an optional boundary.
    No-op unless enforcement is enabled (matching the pre-existing gate; the
    existence check only runs where this guard already made an inventory
    call). See issue #392.

    group_cache memoizes fetch_device_group_ids by device id for the duration
    of the caller's request or batch. Callers that omit it (the single-create
    path) get a cache scoped to just this call, so the two lookups below are
    memoized against each other but not across separate connections. The bulk
    path (create_connections_bulk) pre-resolves its whole cache up front and
    aborts the entire batch on any unverifiable device before this function
    ever runs a row through it, so the None fail-open branch below is live
    only for the single-create path in practice.
    """
    if not settings.enforce_device_group_boundaries:
        return
    cache: GroupCache = group_cache if group_cache is not None else {}
    try:
        a_groups = await _cached_fetch_group_ids(body.device_a_id, bearer_token or "", cache)
        b_groups = await _cached_fetch_group_ids(body.device_b_id, bearer_token or "", cache)
    except DeviceNotFoundError as exc:
        # The end is named as the body and the create forms name it, never by the
        # device's id (issue #2152); the caller sent the id it stands for.
        side = "A" if exc.device_id == body.device_a_id else "B"
        raise HTTPException(status_code=422, detail=f"Device {side} does not exist") from exc
    except DeviceGroupsUnreadableError:
        raise HTTPException(
            status_code=503,
            detail=(
                "Could not verify device-group membership; the connection was not "
                "created. Retry the request."
            ),
        ) from None
    if a_groups is None or b_groups is None:
        logger.warning(
            "device_group_boundary_unverified",
            extra={"device_a_id": str(body.device_a_id), "device_b_id": str(body.device_b_id)},
        )
        return
    if a_groups and b_groups and a_groups.isdisjoint(b_groups):
        raise HTTPException(
            status_code=422,
            detail=(
                "Devices belong to different device groups and share none; "
                "cross-group cabling is disabled."
            ),
        )


async def _validate_connection_row(
    body: ConnectionCreate,
    bearer_token: str | None,
    group_cache: GroupCache | None = None,
) -> None:
    """Validate one connection row: self-loop then device-group boundary.

    Raises HTTPException on rejection. Shared by the single-create and bulk
    paths so both apply exactly the same rules; the bulk path passes a
    group_cache shared across the whole batch, the single path does not.
    """
    if body.device_a_id == body.device_b_id and body.port_a == body.port_b:
        raise HTTPException(
            status_code=422,
            detail="Cannot connect a port to itself",
        )
    await _enforce_device_group_boundary(body, bearer_token, group_cache)


def _build_connection(body: ConnectionCreate, created_by: str) -> Connection:
    # The id is set here, not at insert, so the sharing checks can name the cable
    # before it is in the session.
    return Connection(
        id=uuid.uuid4(),
        device_a_id=body.device_a_id,
        port_a=body.port_a,
        device_b_id=body.device_b_id,
        port_b=body.port_b,
        connection_type=body.connection_type,
        notes=body.notes,
        sharing=body.sharing,
        created_by=created_by,
    )


async def create_connection(
    db: AsyncSession,
    body: ConnectionCreate,
    created_by: str,
    bearer_token: str | None = None,
) -> Connection:
    """Create one connection. A `shared` create (BB-SHARE-2) has its chain checked and
    made shared by ``link_sharing.apply_sharing``, which adds the new cable only once
    every check passed and commits; a refusal writes nothing. An `exclusive` create
    that would join a shared chain is refused with 409 (``check_new_exclusive_cables``),
    and writes nothing."""
    await _validate_connection_row(body, bearer_token)
    conn = _build_connection(body, created_by)
    if body.sharing == SHARING_SHARED:
        try:
            await apply_sharing(db, conn, SHARING_SHARED, created_by, creating=True)
        except BaseException:
            await db.rollback()
            raise
    else:
        (verdict,) = await check_new_exclusive_cables(db, [conn])
        if verdict is not None:
            await db.rollback()
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "sharing_chain_changed"
                    if verdict == CHAIN_CHANGED_MESSAGE
                    else "sharing_chain_joined",
                    "message": verdict,
                },
            )
        db.add(conn)
        await db.commit()
    await db.refresh(conn)
    return conn


async def create_connections_bulk(
    db: AsyncSession,
    items: list[ConnectionCreate],
    created_by: str,
    bearer_token: str | None = None,
) -> ConnectionBulkReport:
    """Validate every row, then insert all valid rows and commit once.

    A row rejected by validation never blocks its siblings: rejections are
    collected per-row and the batch still creates everything that validates.
    Duplicate rows (including exact repeats) are not deduplicated; that is
    deliberate, matching the single-create endpoint's existing behavior.

    When device-group enforcement is on, every distinct device id referenced
    anywhere in the batch is resolved concurrently up front (see
    _resolve_group_cache_for_batch) before any row is validated, so the
    per-row loop below reads only from that cache and makes no HTTP calls of
    its own. If membership could not be verified for ANY device in the batch,
    the whole request is aborted with 503 and nothing is created or
    committed: see that helper's docstring for why bulk fails closed here
    while the single-create path fails open on a failed call.
    """
    group_cache: GroupCache = {}
    if settings.enforce_device_group_boundaries:
        group_cache = await _resolve_group_cache_for_batch(items, bearer_token or "")
        if any(value is None for value in group_cache.values()):
            unverifiable = sorted(str(k) for k, v in group_cache.items() if v is None)
            logger.warning(
                "bulk_device_group_boundary_unverifiable",
                extra={"device_ids": unverifiable, "item_count": len(items)},
            )
            raise HTTPException(
                status_code=503,
                detail=(
                    "Could not verify device-group membership for one or more "
                    "devices in this batch; no connections were created. Retry "
                    "the request."
                ),
            )

    outcomes: list[tuple[int, str, Connection | None, str | None]] = []
    pending: list[Connection] = []
    for index, item in enumerate(items):
        if item.sharing == SHARING_SHARED:
            # BB-SHARE-2 acts on a whole chain and calls execution; it is one
            # connection at a time, through POST /connections.
            outcomes.append((index, "rejected", None, BULK_SHARED_REFUSAL))
            continue
        try:
            await _validate_connection_row(item, bearer_token, group_cache)
        except HTTPException as exc:
            outcomes.append((index, "rejected", None, str(exc.detail)))
            continue
        conn = _build_connection(item, created_by)
        pending.append(conn)
        outcomes.append((index, "created", conn, None))

    # BB-SHARE-2: no row may join a shared chain; checked for the valid rows together,
    # one inventory read, and the writes key held to the commit.
    if pending:
        verdicts = dict(
            zip(
                (conn.id for conn in pending),
                await check_new_exclusive_cables(db, pending),
                strict=True,
            )
        )
        outcomes = [
            (index, "rejected", None, verdicts[conn.id])
            if conn is not None and verdicts[conn.id] is not None
            else (index, row_status, conn, error)
            for index, row_status, conn, error in outcomes
        ]
        pending = [conn for conn in pending if verdicts[conn.id] is None]
        db.add_all(pending)

    if pending:
        await db.commit()
        # The session is created with expire_on_commit=False (app/database.py),
        # so each pending object's server-generated id is already populated
        # right after commit; only conn.id is read below. db.refresh() here
        # would just re-SELECT every row for no observable benefit, up to 200
        # discarded queries for a full batch. create_connection (single-create)
        # still refreshes because it returns the full row to its caller,
        # including server-generated fields like created_at that this bulk
        # path never reads.
        for conn in pending:
            logger.info(
                "Bulk connection created",
                extra={
                    "connection_id": str(conn.id),
                    "device_a_id": str(conn.device_a_id),
                    "port_a": conn.port_a,
                    "device_b_id": str(conn.device_b_id),
                    "port_b": conn.port_b,
                    "created_by": created_by,
                },
            )

    rows = [
        ConnectionBulkRowResult(
            index=index,
            status=row_status,
            connection_id=conn.id if conn is not None else None,
            error=error,
        )
        for index, row_status, conn, error in outcomes
    ]
    created = len(pending)
    return ConnectionBulkReport(created=created, rejected=len(items) - created, rows=rows)


async def list_connections(
    db: AsyncSession,
    device_id: uuid.UUID | None = None,
    skip: int = 0,
    limit: int = 50,
    visible_device_ids: set[uuid.UUID] | None = None,
) -> tuple[list[Connection], int]:
    """List connections, optionally filtered to a device and/or a visible set.

    visible_device_ids restricts the result to rows where at least one
    endpoint is in that set (issue #719's non-admin filter). It is applied in
    SQL, alongside device_id, so `total` and pagination reflect the filtered
    set rather than a page filtered after the fact. Passing an empty set here
    is the caller's job to short-circuit before calling this at all (see
    list_connections_endpoint); this function does not special-case it, and
    an empty set here would correctly, if uselessly, match nothing.
    """
    query = select(Connection)
    if device_id is not None:
        query = query.where(
            or_(
                Connection.device_a_id == device_id,
                Connection.device_b_id == device_id,
            )
        )
    if visible_device_ids is not None:
        query = query.where(
            or_(
                Connection.device_a_id.in_(visible_device_ids),
                Connection.device_b_id.in_(visible_device_ids),
            )
        )

    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar() or 0

    result = await db.execute(
        # Newest first, then id ascending (issue #1589): a bulk create inserts up to
        # 200 connections in one transaction, so they share created_at, and offset
        # pages over that tie have no defined order without the id.
        query.order_by(Connection.created_at.desc(), Connection.id).offset(skip).limit(limit)
    )
    return list(result.scalars().all()), total


def answered_connection(
    conn: Connection, visible_device_ids: set[uuid.UUID] | None
) -> ConnectionResponse:
    """One connection as the signed-in caller reads it (TOPO-CONN-9).

    `visible_device_ids` is what ``resolve_caller_visibility`` answered for the
    caller: None for an admin or superadmin, who reads every field. Anyone else
    reads every field but `notes`, which is null whether or not the connection has
    any. The answer is a copy and the row itself is never changed, so answering it
    writes nothing back. Every read a non-admin may call answers its rows through
    this function; ``tests/test_connection_notes.py`` lists every route whose answer
    declares `notes` and fails on one it does not know.
    """
    answer = ConnectionResponse.model_validate(conn)
    if visible_device_ids is None:
        return answer
    return answer.model_copy(update={"notes": None})


async def get_connection(db: AsyncSession, connection_id: uuid.UUID) -> Connection | None:
    return await db.get(Connection, connection_id)


async def delete_connection(db: AsyncSession, connection_id: uuid.UUID) -> bool:
    """Delete one connection; False when there is none. A `shared` cable whose chain
    holds more than one cable is refused with 409, and so is a cable whose sharing
    changed while the delete was checked (``link_sharing.check_delete``)."""
    conn = await db.get(Connection, connection_id)
    if conn is None:
        return False
    try:
        await check_delete(db, conn)
    except BaseException:
        await db.rollback()
        raise
    await db.delete(conn)
    await db.commit()
    return True


async def connections_naming_port(
    db: AsyncSession, device_id: uuid.UUID, port_name: str, *, sample_limit: int
) -> tuple[int, list[uuid.UUID]]:
    """Connection rows that name one device port (issue #1023).

    A row names the port when its A end is (device_id, port_name) or its B end
    is; a loopback row naming the port on both ends counts once. Port names
    match exactly, the same string comparison pathfinding uses. Returns the
    true total and a sample of ids sorted by string form, capped at
    `sample_limit`.
    """
    where = or_(
        and_(Connection.device_a_id == device_id, Connection.port_a == port_name),
        and_(Connection.device_b_id == device_id, Connection.port_b == port_name),
    )
    count = (
        await db.execute(select(func.count()).select_from(Connection).where(where))
    ).scalar_one()
    sample = (
        await db.execute(
            select(Connection.id)
            .where(where)
            .order_by(cast(Connection.id, String))
            .limit(sample_limit)
        )
    ).all()
    return count, [c for (c,) in sample]
