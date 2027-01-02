"""Bulk import and export endpoints for devices and templates.

Export endpoints stream a CSV or JSON file of every device (dynamic-instance
devices excepted) or template. Import
endpoints accept an uploaded file, run per-row validation through the existing
create/update service functions, and return a per-row report. A `dry_run` import
writes nothing and returns the same report shape so an operator can preview the
outcome. The rehearsal route does that for templates and the devices that use them in
one request, and never writes. RBAC matches the interactive create paths: import is
admin-only; export is available to any authenticated admin (it can expose field_data,
which may carry secrets).
"""

import uuid

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import Response
from herd_common.bulk_work import run_bulk_work
from herd_common.rehearsal import while_client_waits
from herd_common.validation_errors import body_too_large_error, extends_body_limit
from pydantic import AwareDatetime
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies.auth import require_admin
from app.models.device import Device
from app.models.hypervisor import Hypervisor
from app.models.template import DeviceTemplate
from app.schemas.bulk import BulkImportReport, BulkRehearsalReport
from app.services.bulk_service import (
    DEVICE_CSV_COLUMNS,
    DEVICE_CSV_TEXT_COLUMNS,
    TEMPLATE_CSV_COLUMNS,
    TEMPLATE_CSV_TEXT_COLUMNS,
    TemplateRead,
    device_to_record,
    exportable_device_records,
    import_devices,
    import_templates,
    records_to_csv,
    records_to_json,
    rehearse_import,
    template_to_record,
)

router = APIRouter(tags=["bulk"])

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
    ``MAX_REQUEST_BODY_BYTES``.

    Starlette has already received the upload and spooled it to a temporary file
    by the time a route reads it, so this does not stop the upload early; the body
    limit has already refused a body over the route's envelope, declared or
    streamed. This bounds what is copied out of the spool into memory. The file is
    then decoded and parsed on a bulk worker thread, off the event loop
    (``herd_common.bulk_work``).

    The 413 has the shape the body-limit middleware builds; only the byte count
    in its message tells a client which of the two bounds refused the request.
    """
    raw = await file.read(limit + 1)
    if len(raw) > limit:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=[body_too_large_error(limit)],
        )
    return raw


_CSV_MEDIA = "text/csv"
_JSON_MEDIA = "application/json"


# The device export's count of devices left out (INV-BULK-29). Cabling's topology
# export answers the same header (TOPO-BULK-24); tests/unit/test_export_skipped_header.py
# keeps the two names equal.
EXPORT_SKIPPED_HEADER = "X-Export-Skipped"


def _choose_and_render(choose, render, records, *args):
    """The body and the number of records left out: `render(records, *args)` and 0,
    or, when a `choose` is given, `render` of the records `choose(records)` keeps and
    the number it left out. The one call a bulk worker thread makes for an export."""
    if choose is None:
        return render(records, *args), 0
    kept, left_out = choose(records)
    return render(kept, *args), left_out


async def _export_response(db, records, columns, resource, fmt, text_columns=None, choose=None):
    """The export file. The records are plain values built on the event loop; their
    rendering into one body, and `choose`'s choice of the records to render when one
    is given (the device export's, INV-BULK-29), run on a bulk worker thread (issue
    #1417). The session is closed first, so the request holds no pooled database
    connection while it waits for a bulk slot or renders; nothing after this reads
    the database. An export given a `choose` answers `EXPORT_SKIPPED_HEADER`, the
    number of records it left out, `0` when none was."""
    await db.close()
    if fmt == "json":
        body, skipped = await run_bulk_work(
            _choose_and_render, choose, records_to_json, records, resource
        )
        media = _JSON_MEDIA
        ext = "json"
    else:
        body, skipped = await run_bulk_work(
            _choose_and_render, choose, records_to_csv, records, columns, text_columns
        )
        media = _CSV_MEDIA
        ext = "csv"
    headers = {"Content-Disposition": f'attachment; filename="{resource}.{ext}"'}
    if choose is not None:
        headers[EXPORT_SKIPPED_HEADER] = str(skipped)
    return Response(content=body, media_type=media, headers=headers)


@router.get("/devices/export")
async def export_devices(
    format: str = Query("json", pattern="^(csv|json)$"),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    """Export every device to CSV or JSON. Admin or superadmin only.

    Dynamic-instance devices (those carrying a `request_id`, created by
    execution for one booking) are left out: they have no life outside the
    reservation that made them, and their dynamic template cannot hold a
    device on import (issue #1068). A device whose stored `field_data` nests
    deeper than the request bound is left out too, with one warning naming it
    (`exportable_device_records`, INV-BULK-29, issue #1857), and the response's
    `X-Export-Skipped` header counts those, `0` when none is left out.
    """
    stmt = select(Device).where(Device.request_id.is_(None)).order_by(Device.name)
    devices = (await db.execute(stmt)).unique().scalars().all()
    rows = [(d.id, device_to_record(d)) for d in devices]
    return await _export_response(
        db,
        rows,
        DEVICE_CSV_COLUMNS,
        "devices",
        format,
        DEVICE_CSV_TEXT_COLUMNS,
        choose=exportable_device_records,
    )


TEMPLATE_READ_HALF_DETAIL = (
    "template_id and template_updated_at name one state of a template: give both, or neither"
)


def _template_read(
    template_id: uuid.UUID | None, template_updated_at: AwareDatetime | None
) -> TemplateRead | None:
    """The template a device import says it was made from, None when it does not say. Half of
    it is refused, so a sender never takes the file for judged when it is not."""
    if template_id is None and template_updated_at is None:
        return None
    if template_id is None or template_updated_at is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=TEMPLATE_READ_HALF_DETAIL
        )
    return TemplateRead(template_id, template_updated_at)


@router.post("/devices/import", response_model=BulkImportReport)
@extends_body_limit(lambda: IMPORT_UPLOAD_BYTES)
async def import_devices_endpoint(
    request: Request,
    file: UploadFile = File(...),
    format: str = Query("json", pattern="^(csv|json)$"),
    dry_run: bool = Query(False),
    create_only: bool = Query(False),
    template_id: uuid.UUID | None = Query(None),
    template_updated_at: AwareDatetime | None = Query(None),
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(require_admin),
):
    """Import devices from CSV or JSON. Admin or superadmin only.

    Each row is validated and committed independently; one bad row is rejected
    with a reason without aborting the batch. With dry_run=true nothing is
    written and the full create/update/skip/reject report is returned. With
    create_only=true a row whose name a stored device has is rejected and changes
    nothing, in a dry run and a commit alike; without it, it updates that device.
    With template_id and template_updated_at, the two values as GET /templates/{id}
    answered them, a row is written only on that template and only while it has not
    changed since; any other row is rejected with the reason.
    """
    template_read = _template_read(template_id, template_updated_at)
    raw = await _read_capped(file, IMPORT_UPLOAD_BYTES)
    actor_id = uuid.UUID(payload["sub"])
    actor_name = payload.get("username", "")
    work = import_devices(
        db, raw, format, dry_run, actor_id, actor_name, create_only, template_read
    )
    return await (while_client_waits(request, work) if dry_run else work)


@router.get("/templates/export")
async def export_templates(
    format: str = Query("json", pattern="^(csv|json)$"),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    """Export every template to CSV or JSON. Admin or superadmin only."""
    templates = (
        (await db.execute(select(DeviceTemplate).order_by(DeviceTemplate.name))).scalars().all()
    )
    hypervisor_names = {
        hv_id: hv_name
        for hv_id, hv_name in (await db.execute(select(Hypervisor.id, Hypervisor.name)))
    }
    template_names = {t.id: t.name for t in templates}
    records = [template_to_record(t, hypervisor_names, template_names) for t in templates]
    return await _export_response(
        db, records, TEMPLATE_CSV_COLUMNS, "templates", format, TEMPLATE_CSV_TEXT_COLUMNS
    )


@router.post("/templates/import", response_model=BulkImportReport)
@extends_body_limit(lambda: IMPORT_UPLOAD_BYTES)
async def import_templates_endpoint(
    request: Request,
    file: UploadFile = File(...),
    format: str = Query("json", pattern="^(csv|json)$"),
    dry_run: bool = Query(False),
    create_only: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(require_admin),
):
    """Import templates from CSV or JSON. Admin or superadmin only.

    Templates should be imported before devices so device imports can resolve
    their template_name references. Per-row error handling, dry_run, and
    create_only match the device import endpoint: with create_only=true a row whose
    name a stored template has is rejected and changes nothing.
    """
    raw = await _read_capped(file, IMPORT_UPLOAD_BYTES)
    actor_id = uuid.UUID(payload["sub"])
    work = import_templates(db, raw, format, dry_run, actor_id, create_only)
    return await (while_client_waits(request, work) if dry_run else work)


@router.post("/import/rehearsal", response_model=BulkRehearsalReport)
@extends_body_limit(lambda: IMPORT_UPLOAD_BYTES)
async def rehearse_import_endpoint(
    request: Request,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(require_admin),
):
    """Rehearse an import of templates and of devices that use them. Admin or superadmin
    only.

    The file is one JSON document, {"templates": [...], "devices": [...]}, each item as
    the two imports take it. The answer holds what a create-only import of the templates,
    and then one of the devices, would report. A device whose template's own row is
    rejected is rejected too, also when a stored template has the name. Nothing is ever
    written; the two imports write.
    """
    raw = await _read_capped(file, IMPORT_UPLOAD_BYTES)
    actor_id = uuid.UUID(payload["sub"])
    work = rehearse_import(db, raw, actor_id, payload.get("username", ""))
    return await while_client_waits(request, work)
