import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from herd_common.column_text import ColumnText
from herd_common.internal_auth import internal_token_matches
from herd_common.validation_errors import LARGE_JSON_BODY_BYTES, extends_body_limit
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.dependencies import get_current_user_payload, require_admin
from app.routes.forks import CONNECTION_ID_SAMPLE_LIMIT
from app.schemas.connection import (
    ConnectionBulkCreate,
    ConnectionBulkReport,
    ConnectionCreate,
    ConnectionResponse,
    ConnectionsByPortResponse,
    ConnectionUpdate,
    ListedConnectionResponse,
    PaginatedConnectionResponse,
    PaginatedListedConnectionResponse,
    SharingChainResponse,
)
from app.services.connection_service import (
    answered_connection,
    connections_naming_port,
    create_connection,
    create_connections_bulk,
    delete_connection,
    get_connection,
    list_connections,
)
from app.services.device_types import answered_name, fetch_cable_ends
from app.services.link_sharing import (
    INVENTORY_UNAVAILABLE_DETAIL,
    DeviceTypesUnavailable,
    apply_sharing,
    shareability_refusal,
    walk_chain,
)
from app.services.visible_devices import resolve_caller_visibility

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/connections", tags=["connections"])


def _extract_bearer_token(authorization: str | None) -> str | None:
    """Pull the raw token out of an ``Authorization: Bearer <token>`` header.

    Shared by the single-create and bulk endpoints below so there is one
    place to fix if the extraction ever regresses. A dropped or mis-extracted
    token degrades silently: the device-group boundary check just fails open
    (or, for bulk since the fail-closed change, aborts the batch) as if
    inventory were unreachable, with no loud error to catch it.
    """
    return authorization.removeprefix("Bearer ").strip() if authorization else None


@router.get("", response_model=PaginatedListedConnectionResponse)
async def list_connections_endpoint(
    device_id: uuid.UUID | None = Query(None, description="Filter by device on either side"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    payload: dict = Depends(get_current_user_payload),
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """List backend connections, available to all authenticated users.

    Admins (admin or superadmin) see every connection, unfiltered. A
    non-admin caller is restricted to connections where at least one
    endpoint device is visible to them (issue #719): the fleet-wide dump
    was a reconnaissance step for the fork-membership exploit (#701),
    exposing device ids and port names for gear the caller could not
    otherwise see. Visibility is resolved from inventory by forwarding the
    caller's own JWT via `resolve_caller_visibility` (issue #763's shared
    entry point, alongside the topology validate and pathfind routes); this
    fails CLOSED for non-admins (503, nothing returned) if inventory cannot
    answer, since a broken visibility check must never fall back to an
    unfiltered list. An empty visible set is a legitimate "sees nothing" and
    short-circuits to an empty page without querying the database.

    Each cable carries the NAME of the device at each end and whether the caller may read
    that device (issue #2154, TOPO-CONN-15). A device they may not read is named only when
    the other end is a device under test they may read (`answered_name`), so a regular
    user reads what their device is cabled to without any wider device visibility. Only
    the ends of the rows being answered are named, after the visibility filter has chosen
    them: no id the caller sends is ever named by itself. A name that is withheld or
    cannot be read is null and never costs the caller the cable. No pooled database
    connection is held during the name read. `notes` is null for a non-admin
    (``answered_connection``, TOPO-CONN-9).
    """
    visible_ids = await resolve_caller_visibility(
        payload,
        authorization,
        unavailable_detail=(
            "Could not verify device visibility; connections were not returned. Retry the request."
        ),
    )
    if visible_ids is not None and not visible_ids:
        return PaginatedListedConnectionResponse(items=[], total=0, skip=skip, limit=limit)

    rows, total = await list_connections(
        db, device_id=device_id, skip=skip, limit=limit, visible_device_ids=visible_ids
    )
    # `close()` expunges the rows without expiring them, so they stay readable.
    await db.close()
    ids = dict.fromkeys(end for row in rows for end in (row.device_a_id, row.device_b_id))
    ends = await fetch_cable_ends(list(ids))

    def visible(device: uuid.UUID) -> bool:
        return visible_ids is None or device in visible_ids

    def name(device: uuid.UUID, other: uuid.UUID) -> str | None:
        return answered_name(ends.get(device), visible(device), ends.get(other), visible(other))

    items = [
        ListedConnectionResponse(
            **answered_connection(row, visible_ids).model_dump(),
            device_a_name=name(row.device_a_id, row.device_b_id),
            device_a_visible=visible(row.device_a_id),
            device_b_name=name(row.device_b_id, row.device_a_id),
            device_b_visible=visible(row.device_b_id),
        )
        for row in rows
    ]
    return PaginatedListedConnectionResponse(items=items, total=total, skip=skip, limit=limit)


@router.get("/internal", response_model=PaginatedConnectionResponse)
async def list_connections_internal(
    device_id: uuid.UUID | None = Query(None, description="Filter by device on either side"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    x_internal_token: str = Header(...),
    db: AsyncSession = Depends(get_db),
):
    """List connections. Internal service-to-service endpoint, guarded by token."""
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    items, total = await list_connections(db, device_id=device_id, skip=skip, limit=limit)
    return PaginatedConnectionResponse(items=items, total=total, skip=skip, limit=limit)


@router.get("/internal/by-port", response_model=ConnectionsByPortResponse)
async def list_connections_by_port_internal(
    device_id: Annotated[uuid.UUID, Query(description="The device that owns the port")],
    port_name: Annotated[ColumnText, Query(min_length=1, max_length=255)],
    x_internal_token: str = Header(..., alias="X-Internal-Token"),
    db: AsyncSession = Depends(get_db),
):
    """What cabling connections still name one device port (issue #1023).

    Inventory's port DELETE and port rename guard asks this before it removes
    or renames a port: a `Connection` stores its ports by NAME (`port_a`,
    `port_b`), with no reference to inventory's port id, so a deleted or renamed
    port would leave every cable that names it pointing at a port that no
    longer exists. The port name is a query parameter because port names carry
    slashes (`ge-0/0/1`). Same answer shape as the connection part of
    `GET /internal/forks/by-device/{id}`: the true count plus a sorted id sample
    capped at CONNECTION_ID_SAMPLE_LIMIT. Unknown device or port: zero and
    empty, never a 404 (absence is an answer here).
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    count, ids = await connections_naming_port(
        db, device_id, port_name, sample_limit=CONNECTION_ID_SAMPLE_LIMIT
    )
    return ConnectionsByPortResponse(connection_count=count, connection_ids=ids)


@router.get("/{connection_id}", response_model=ConnectionResponse)
async def get_connection_endpoint(
    connection_id: uuid.UUID,
    payload: dict = Depends(get_current_user_payload),
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """Get a single backend connection, under the list's visibility rule.

    Admins read any connection. A non-admin reads a connection only when at least
    one endpoint device is visible to them, the same rule ``list_connections_endpoint``
    applies (issue #719); a connection with no visible end answers the same 404 an
    unknown id gets (issue #1008), so hidden and absent are indistinguishable.
    Visibility is resolved first, through ``resolve_caller_visibility``, so an
    unanswerable lookup is a 503 for every id and never an existence oracle.
    `notes` is null for a non-admin (``answered_connection``, TOPO-CONN-9).
    """
    visible_ids = await resolve_caller_visibility(
        payload,
        authorization,
        unavailable_detail=(
            "Could not verify device visibility; the connection was not returned. "
            "Retry the request."
        ),
    )
    conn = await get_connection(db, connection_id)
    if not conn or (
        visible_ids is not None
        and conn.device_a_id not in visible_ids
        and conn.device_b_id not in visible_ids
    ):
        raise HTTPException(status_code=404, detail="Connection not found")
    return answered_connection(conn, visible_ids)


@router.post("", response_model=ConnectionResponse, status_code=status.HTTP_201_CREATED)
async def create_connection_endpoint(
    body: ConnectionCreate,
    payload: dict = Depends(require_admin),
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Create a backend connection between two device ports. Admin or superadmin only.
    This represents a physical cable or virtual link that end-users do not configure directly.
    """
    created_by = payload.get("username", "unknown")
    # Forward the caller's JWT so the device-group boundary check can read each
    # device's group membership from inventory as the real user.
    bearer_token = _extract_bearer_token(authorization)
    conn = await create_connection(db, body, created_by, bearer_token=bearer_token)
    logger.info(
        "Connection created",
        extra={
            "connection_id": str(conn.id),
            "device_a_id": str(body.device_a_id),
            "device_b_id": str(body.device_b_id),
            "created_by": created_by,
        },
    )
    return conn


@router.post("/bulk", response_model=ConnectionBulkReport)
# Up to 200 items of up to 2,745 bytes each of ASCII by the schema's bounds, 549211
# bytes in all
# (issue #1484): a large JSON body.
@extends_body_limit(lambda: LARGE_JSON_BODY_BYTES)
async def create_connections_bulk_endpoint(
    body: ConnectionBulkCreate,
    payload: dict = Depends(require_admin),
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Create up to 200 backend connections in one request. Admin or superadmin
    only, same gate and per-row rules (self-loop, device-group boundary) as
    the single-create endpoint above.

    Every row is validated before anything is inserted, and all valid rows
    are inserted together in one commit. A rejected row never blocks its
    siblings: this always returns 200 with a per-row report, even when some
    or every row is rejected. 422 is reserved for schema-level failures (an
    empty or over-cap items list, a malformed row), which Pydantic handles
    before this function runs. 503 is reserved for a batch-wide failure: if
    device-group membership could not be verified for some device in the
    batch, nothing is created at all (see create_connections_bulk).
    """
    created_by = payload.get("username", "unknown")
    bearer_token = _extract_bearer_token(authorization)
    report = await create_connections_bulk(db, body.items, created_by, bearer_token=bearer_token)
    logger.info(
        "Bulk connections processed",
        extra={
            "connections_created": report.created,
            "connections_rejected": report.rejected,
            "total": len(body.items),
            "created_by": created_by,
        },
    )
    return report


@router.delete("/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_connection_endpoint(
    connection_id: uuid.UUID,
    payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Remove a backend connection. Admin or superadmin only."""
    deleted = await delete_connection(db, connection_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Connection not found")
    logger.info(
        "Connection deleted",
        extra={
            "connection_id": str(connection_id),
            "deleted_by": payload.get("username", "unknown"),
        },
    )


@router.patch("/{connection_id}", response_model=ConnectionResponse)
async def update_connection_endpoint(
    connection_id: uuid.UUID,
    body: ConnectionUpdate,
    payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Change a connection's sharing, admin only (BB-SHARE-2, BB-SHARE-4).

    The whole chain of the connection changes together (``link_sharing``), and only
    when it is the chain the body names; the answer is the connection asked for, as
    it now is. An unknown id is 404.
    """
    conn = await get_connection(db, connection_id)
    if conn is None:
        raise HTTPException(status_code=404, detail="Connection not found")
    actor = payload.get("username", "unknown")
    changed = await apply_sharing(db, conn, body.sharing, actor, expected=body.connection_ids)
    if changed:
        logger.info(
            "Connection sharing changed",
            extra={
                "connection_id": str(connection_id),
                "sharing": body.sharing,
                "changed_connection_ids": [str(c) for c in changed],
                "modified_by": actor,
            },
        )
    await db.refresh(conn)
    return conn


@router.get("/{connection_id}/sharing-chain", response_model=SharingChainResponse)
async def get_sharing_chain_endpoint(
    connection_id: uuid.UUID,
    payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """The chain a change to this connection's sharing would act on, admin only.

    Read only: the same walk and the same 422 checks as the change, with no call to
    execution, so `shareable` true does not promise the change passes its 409 checks.
    An unknown id is 404; inventory unable to answer is 503.
    """
    conn = await get_connection(db, connection_id)
    if conn is None:
        raise HTTPException(status_code=404, detail="Connection not found")
    try:
        chain = await walk_chain(db, conn)
    except DeviceTypesUnavailable:
        raise HTTPException(status_code=503, detail=INVENTORY_UNAVAILABLE_DETAIL) from None
    refusal = shareability_refusal(chain)
    return SharingChainResponse(
        connection_ids=chain.cable_ids,
        end_device_ids=sorted(chain.ends, key=str),
        shareable=refusal is None,
        refusal=refusal,
    )
