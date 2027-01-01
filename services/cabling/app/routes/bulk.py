"""Bulk import and export endpoints for topologies.

Export streams every topology as CSV (a flat edge list) or JSON (the full canvas
with device references carried by the name each device has now), each with its id.
Import accepts an uploaded file, resolves device names to local ids via the inventory
service, runs the existing validator so an unreachable edge is rejected, and creates or updates
the topology each row names, by its id or, without one, by its name, never another
(issue #2382). A dry_run import writes nothing and returns the per-row report.

RBAC matches the interactive topology surface: creating topologies is open to any
authenticated user, so import is too; export likewise. The per-topology
creator-or-admin gate that governs PUT /topologies/{id} is enforced per row on
the import update path (issue #464): a row matching a topology created by
another user is rejected, not silently skipped, unless the actor is an admin.

Visibility (issue #908): import used to resolve every device name and run the
full validator against the unredacted canvas regardless of caller, reopening
the #763 visibility oracle (device existence, reachability, and L3 config) for
any non-admin, with dry_run=true making it a free, side-effect-free probe. The
route now forwards the caller's Authorization header so
`import_topologies` can resolve the caller's visibility the same way
POST /topologies/{id}/validate does.
"""

import uuid

from fastapi import (
    APIRouter,
    Depends,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import Response
from herd_common.bulk_work import run_bulk_work
from herd_common.rehearsal import while_client_waits
from herd_common.validation_errors import body_too_large_error, extends_body_limit
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user_payload
from app.models.topology import Topology
from app.schemas.bulk import BulkImportReport
from app.services.bulk_service import (
    current_device_names,
    import_topologies,
    read_export,
    render_export,
)

router = APIRouter(prefix="/topologies", tags=["topology-bulk"])

# The export's count of topologies left out (TOPO-BULK-24).
EXPORT_SKIPPED_HEADER = "X-Export-Skipped"

# The import file bound, and the extra the route declares for the request body
# limit (issue #1466). It caps the file itself: `_read_capped` reads one byte
# past it and refuses the rest, so unlike the envelope this cap does not grow
# when an operator raises MAX_REQUEST_BODY_BYTES.
IMPORT_UPLOAD_BYTES = 10 * 1024 * 1024


async def _read_capped(file: UploadFile, limit: int) -> bytes:
    """Read one upload, up to ``limit``, and refuse a longer one (issue #1417).

    A single ``file.read(limit + 1)``, then a length check: reading one byte past
    the bound is what makes the refusal exact at the byte. The route's
    ``extends_body_limit`` bound is on the request body, the whole multipart
    envelope, so a file can be at most that size less the form overhead; this is
    the per-file bound, and it does not grow when an operator raises
    ``MAX_REQUEST_BODY_BYTES``. The 413 has the shape the body-limit middleware
    builds, with this bound's byte count in its message.

    Starlette has already received the upload and spooled it to a temporary file
    by the time a route reads it, so this bounds what is copied out of the spool
    into memory and not the upload itself; the body limit has already refused a
    body over the route's envelope, declared or streamed. The file is then decoded
    and parsed on a bulk worker thread, off the event loop
    (``herd_common.bulk_work``).
    """
    raw = await file.read(limit + 1)
    if len(raw) > limit:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=[body_too_large_error(limit)],
        )
    return raw


@router.get("/export")
async def export_topologies(
    format: str = Query("json", pattern="^(csv|json)$"),
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
    authorization: str | None = Header(None),
):
    """Export every topology to CSV or JSON.

    JSON is the lossless round-trip format (full canvas, device references by
    name). CSV is a flat edge list, convenient for spreadsheets but it does not
    carry isolated nodes.

    Issue #2442: a device is named as inventory names it now, so the file imported back
    unchanged leaves every device as it is. A device the caller may not see, or one that
    was deleted, keeps the name its canvas stores. When inventory does not answer, the
    export is a 503 and there is no file.
    """
    topologies = list(
        (await db.execute(select(Topology).order_by(Topology.name, Topology.id))).scalars().all()
    )
    # Issue #1417: the canvases are read, and the records and the body built, on a bulk
    # worker thread. The session is closed first, so the request holds no pooled
    # connection while it waits for a slot, asks inventory, or renders. `close()`
    # expunges the topologies without expiring them (a rollback would expire them, and
    # the thread's reads would then try to load them again), so their loaded `id`,
    # `name`, and `canvas_data` stay readable.
    await db.close()
    kept, skipped, device_ids = await run_bulk_work(read_export, topologies)
    names = await current_device_names(device_ids, payload, authorization)
    body = await run_bulk_work(render_export, kept, format, names)
    media, ext = ("text/csv", "csv") if format == "csv" else ("application/json", "json")
    return Response(
        content=body,
        media_type=media,
        headers={
            "Content-Disposition": f'attachment; filename="topologies.{ext}"',
            # How many topologies were left out for a stored canvas that does not
            # have the shape every reader assumes (bulk_service._readable_topologies).
            EXPORT_SKIPPED_HEADER: str(skipped),
        },
    )


@router.post("/import", response_model=BulkImportReport)
@extends_body_limit(lambda: IMPORT_UPLOAD_BYTES)
async def import_topologies_endpoint(
    request: Request,
    file: UploadFile = File(...),
    format: str = Query("json", pattern="^(csv|json)$"),
    dry_run: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
    authorization: str | None = Header(None),
):
    """Import topologies from CSV or JSON.

    A row with an id, which an export writes, updates that topology and no other. A
    row without one updates the topology of exactly its name, and is rejected when
    that could be more than one. A JSON row whose `canvas` is absent or null updates
    none: it is rejected when it names a topology it could update (issue #2443). A row
    that matches none creates a topology, an empty one when it has no canvas. A row
    whose id no topology here has never updates one that has its name: it is
    rejected. An update that changes the canvas appends a version. Updating is
    creator-or-admin, enforced per row: a row naming a topology created by another
    user is rejected with a pinned not_authorized reason (admins bypass, matching
    the interactive PUT). Each is validated
    through the existing build_adjacency_graph / validate path before any write;
    one with an unreachable edge is rejected. A topology held by another user's
    active reservation is not silently rewired: a would-be update to its wiring
    is rejected per-row (admins bypass this, matching the interactive PUT).
    Per-row error handling keeps one bad topology from aborting the batch. With
    dry_run=true nothing is written and the full report is returned.

    Issue #908: for a non-admin caller, every device reference (by name, or by
    a raw id that bypassed name resolution) that resolves outside the caller's
    device-group visibility is treated exactly like an unresolved reference,
    and the canvas is redacted before validation, mirroring
    POST /topologies/{id}/validate (issue #763). Admins are never filtered and
    never trigger the visibility lookup. An unanswerable visibility lookup
    fails CLOSED with a 503; nothing is written for that request.
    """
    raw = await _read_capped(file, IMPORT_UPLOAD_BYTES)
    actor_id = uuid.UUID(payload["sub"])
    actor_name = payload.get("username", "")
    actor_role = payload.get("role", "user")
    work = import_topologies(
        db, raw, format, dry_run, actor_id, actor_name, actor_role, authorization=authorization
    )
    return await (while_client_waits(request, work) if dry_run else work)
