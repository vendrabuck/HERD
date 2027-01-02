"""Bulk import and export of devices and templates.

Export serializes rows to CSV or JSON. Import parses a file, resolves
cross-instance references by natural identity (template by name, driver by
name), validates each row against the existing Pydantic schemas, and calls the
existing create/update service functions row by row. Per-row error handling
means one bad row is rejected with a reason while the rest of the batch
proceeds. A `dry_run` import is a full rehearsal (issue #1017): it runs the
same create/update service functions on a
`herd_common.rehearsal.rehearsal_session`, inside a transaction that is rolled
back at the end, so the dry-run report matches the committing run row for row
and nothing is written. Rehearsals take turns, so one never refuses a row of
another (issue #2600). `rehearse_import` runs both importers' rows in one such
rehearsal, the templates first, so devices can be judged on templates that are not
stored yet (issue #2610).

Off the event loop (issue #1417): an import's decode, CSV or JSON parse, lone
surrogate scan, and the decode of every row's JSON cell (`field_data`, `sections`)
run on a worker thread through `herd_common.bulk_work.run_bulk_work` before the
first query (`_read_device_import`, `_read_template_import`, `_read_rehearsal`); the row loop, its
schema checks, and every database call stay on the event loop in the request's
session. An export's rendering of its records into one body runs the same way, and
so does the device export's choice of records (`exportable_device_records`).

A rejected row's reason is fixed wording chosen by this module, never the text of
an exception (`_row_failure_reason`): a schema error names each field and its
message (`_validation_reason`), a service's refusal keeps its own fixed detail,
and a row the database refuses is named by the refusal's class (its SQLSTATE, or
SQLite's error code) alone.

There is no cross-schema bulk path: this lives in the inventory service and only
touches the inventory schema, matching the service-boundary rule.
"""

import csv
import io
import json
import logging
import uuid
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from fastapi import HTTPException
from herd_common.bulk_work import run_bulk_work
from herd_common.csv_import import read_csv_rows
from herd_common.csv_safety import csv_safe_cell, csv_unsafe_cell
from herd_common.json_depth import JSON_OBJECT_MAX_DEPTH, nested_deeper_than
from herd_common.rehearsal import rehearsal_session
from herd_common.timeutil import to_utc_instant
from herd_common.validation_errors import holds_lone_surrogate
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, PendingRollbackError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.device import Device
from app.models.driver_package import DriverPackage
from app.models.hypervisor import Hypervisor
from app.models.template import DeviceTemplate
from app.schemas.bulk import BulkImportReport, BulkRehearsalReport, RowResult
from app.schemas.column_bounds import ColumnText
from app.schemas.device import DeviceCreate, DeviceUpdate
from app.schemas.template import TemplateCreate, TemplateType, TemplateUpdate
from app.services.db_refusal import sqlstate_of
from app.services.inventory_service import (
    create_device,
    device_name_taken_detail,
    update_device,
)
from app.services.template_service import (
    create_template,
    template_name_taken_detail,
    update_template,
)

# Column order for device CSV export/import. field_data is JSON-encoded into a
# single cell so the CSV round-trips a nested object.
DEVICE_CSV_COLUMNS = [
    "name",
    "template_name",
    "topology_type",
    "status",
    "field_data",
    "poll_interval_seconds",
]

# Column order for template CSV export/import. sections is JSON-encoded into a
# single cell.
TEMPLATE_CSV_COLUMNS = [
    "name",
    "template_type",
    "driver_name",
    "hypervisor_name",
    "port_template_name",
    "exclusive",
    "icon",
    "description",
    "vendor",
    "model",
    "part_number",
    "sections",
    "poll_interval_seconds",
]

# issue #910: the columns above that carry free text and must be run through
# csv_safe_cell on export and csv_unsafe_cell on import. Excluded deliberately:
# topology_type, status, template_type (fixed enumerations), exclusive and
# poll_interval_seconds (formatted bool/number), and field_data/sections
# (JSON-encoded blobs whose first character is always "{" or "[", never a
# trigger, and which prefixing a quote onto would break json.loads on import).
DEVICE_CSV_TEXT_COLUMNS = {"name", "template_name"}
TEMPLATE_CSV_TEXT_COLUMNS = {
    "name",
    "driver_name",
    "hypervisor_name",
    "port_template_name",
    "icon",
    "description",
    "vendor",
    "model",
    "part_number",
}

# A JSON import file, or a JSON cell of a CSV row, holding a lone surrogate (an escape
# such as \ud800 with no pair): a value no response, database write, or later read can
# encode. The whole JSON file is refused; a CSV row with such a cell is rejected.
IMPORT_NOT_TEXT_DETAIL = (
    "Import file holds a lone surrogate escape, which is not valid text; fix it and retry"
)
JSON_CELL_NOT_TEXT_REASON = "a JSON cell holds a lone surrogate escape, which is not valid text"

# A JSON import file, or a JSON cell of a CSV row, that `json.loads` refuses for its
# shape rather than its syntax (issue #1511): nested deeper than the C parser's
# recursion budget (RecursionError), or holding an integer literal longer than
# Python's integer string conversion limit, 4,300 digits (a ValueError that is not a
# JSONDecodeError). Both answers are fixed and name no part of the file or the
# exception. The whole JSON file is refused; a CSV row with such a cell is rejected.
IMPORT_JSON_UNREADABLE_DETAIL = (
    "Invalid JSON: the document is nested too deeply or holds a number too long to read"
)
JSON_CELL_UNREADABLE_REASON = "a JSON cell is nested too deeply or holds a number too long to read"

# The document of a rehearsal of templates and devices together (issue #2610).
REHEARSAL_SHAPE_DETAIL = "Rehearsal must be an object with a 'templates' list and a 'devices' list"

# A JSON import item the row loop cannot read (issue #1573): an item that is not an
# object (a list, string, number, boolean, or null), or an object whose `name` is not
# a string. A non-object item, or a name that is a nonzero number, true, or a non-empty
# list or object, answered 500 at the first `.get` or `.strip`; a name that is 0,
# false, [], or {} was read as missing. The item is now a rejected row with one of
# these fixed reasons and the other rows are judged on their own. A CSV row is always
# an object of strings, so it never meets either.
ROW_NOT_AN_OBJECT_REASON = "row is not an object"
NAME_NOT_A_STRING_REASON = "name: must be a string"

# A row whose own name names nothing the import may write (issue #2377). The second: no
# stored device or template has the name as the row writes it, and one has it without
# the spaces at its ends. Writing the row there would replace that one's values with
# another's, so the row is refused; the reason names both, as an admin may list every
# device and template and only an admin runs an import (INV-BULK-1).
MISSING_NAME_REASON = "missing required field: name"
_DIFFERS_BY_OUTER_SPACE = (
    "no {kind} is named {written!r}, but one is named {stored!r}, and the names differ "
    "only by a space at the start or end; "
)
NAME_DIFFERS_BY_OUTER_SPACE_REASON = (
    _DIFFERS_BY_OUTER_SPACE
    + "correct the name to update {stored!r}, or give a new {kind} another name"
)
# The same refusal in a create-only import, which updates nothing.
CREATE_ONLY_NAME_DIFFERS_REASON = _DIFFERS_BY_OUTER_SPACE + "give a new {kind} another name"

# A reference cell (`template_name`, `driver_name`, `hypervisor_name`,
# `port_template_name`) that is present, not null, and not a string, in a JSON import; a
# poll interval cell that is not a whole number; and an `exclusive` cell that is none of
# the words `_coerce_bool` reads. `{field}` is the column's name, never its value.
CELL_NOT_A_STRING_REASON = "{field}: must be a string"
POLL_NOT_A_WHOLE_NUMBER_REASON = "poll_interval_seconds: must be a whole number"
EXCLUSIVE_NOT_A_BOOLEAN_REASON = "exclusive: must be true, yes, y, or 1, or else false, no, n, or 0"
# A JSON cell (`field_data`, `sections`) in a JSON import that is neither an object,
# a list, nor JSON text (a number or a boolean).
JSON_CELL_NOT_JSON_REASON = "a JSON cell must be an object, a list, or JSON text"

# A device row of a rehearsal of templates and devices together whose template's own row
# was rejected (issue #2610). Without it the row would be judged on a stored template of
# the name, whose fields are not the ones the file gives.
TEMPLATE_REFUSED_REASON = "its template {name!r} was refused in the same file"

# A row for an existing device that names another template (issue #2336): the update
# route cannot move a device either, so the row is refused rather than reported as an
# update that left the template as it was. The reason names both templates: only an
# admin runs an import (INV-BULK-1), and an admin may list every template.
DEVICE_ON_ANOTHER_TEMPLATE_REASON = (
    "the device is on template {stored!r} and the row names {named!r}; "
    "an import cannot move a device to another template"
)

# The rows of a device import that names the template it was made from (`TemplateRead`),
# where that template is not the one the row would be written on. `{name!r}` is the row's
# `template_name`, which can be another template's: the first two say only that the row names
# it, never that it is the one that changed. Each ends with what to do: a page shows the
# reason as it is.
TEMPLATE_CHANGED_REASON = (
    "the row names template {name!r}, and the template that was read for it was changed since; "
    "plan the row again on the template as it is now"
)
TEMPLATE_GONE_REASON = (
    "the row names template {name!r}, and the template that was read for it does not exist any "
    "more; plan the row again on another template"
)
ANOTHER_TEMPLATE_READ_REASON = (
    "the row names template {name!r}, which is not the template that was read for it; plan the "
    "row again on the template it names"
)

# A row for an existing template that carries another type (issue #2397): the type cannot
# change after the create, so the row is refused as the device row above is. Both types
# are one of `TemplateType`: any other cell is the schema's to refuse.
TEMPLATE_OF_ANOTHER_TYPE_REASON = (
    "the template is of type {stored!r} and the row says {named!r}; "
    "an import cannot change a template's type"
)

# A row the database refuses. The reason names the refusal's class, read from the
# SQLSTATE Postgres (asyncpg) gives, or the error code SQLite gives, never from the
# exception's text. The create and update functions answer a duplicate name or a
# missing reference with their own fixed details; the class 23 entries name such a
# refusal raised outside them.
DATABASE_REFUSED_REASON = "the database refused the row"
# A failure of the database rather than of the row (SQLSTATE classes 08, 40, 53,
# and 57, or a connection the driver reports lost): the same row may import on a
# second run.
DATABASE_UNAVAILABLE_REASON = "the database was unavailable or busy; run the import again"
_TRANSIENT_SQLSTATE_CLASSES = frozenset({"08", "40", "53", "57"})
_SQLSTATE_REASONS = {
    "23505": "a value that must be unique is already in use",
    "23503": "a record the row refers to does not exist",
    "23502": "a required value is missing",
    "23514": "a value is outside what the database allows",
    "22001": "a value is longer than its column allows",
    "22003": "a number is out of range for its column",
    "22021": "a value holds a character the database cannot store, such as a NUL",
    "22P05": "a value holds a character the database cannot store, such as a NUL",
}
# By SQLSTATE class, for a code the table above does not name.
_SQLSTATE_CLASS_REASONS = {
    "23": "a value breaks a database constraint",
    "22": "a value does not fit the type of its column",
}
# Any other failure of a row: no exception text, only the fact.
ROW_UNEXPECTED_REASON = "the row could not be imported"

# The one turn that every rehearsal of this service waits for: a device file and a
# template file can want names and rows of a document that holds both.
REHEARSAL_TURN = "inventory"

logger = logging.getLogger(__name__)


class _RowReasonError(ValueError):
    """A row failure whose text is a reason this module chose: one of the fixed
    reasons above, or a JSON decoder's message (`_json_syntax_reason`). Never built
    from a cell's value or from another exception's text."""


@dataclass(frozen=True)
class TemplateRead:
    """The template a device import was made from, as its sender read it. Every write of a
    template moves its `updated_at` (INV-BULK-34), so the two name one state of it."""

    id: uuid.UUID
    updated_at: datetime


def _json_syntax_reason(exc: json.JSONDecodeError) -> str:
    """The decoder's message and position, built from its parts: the C decoder's
    messages are fixed wording that names no content."""
    return f"{exc.msg}: line {exc.lineno} column {exc.colno} (char {exc.pos})"


def _database_reason(exc: DBAPIError) -> str:
    sqlstate = sqlstate_of(exc)
    logger.warning("bulk import row refused by the database: sqlstate=%s", sqlstate or "none")
    if exc.connection_invalidated or (sqlstate or "")[:2] in _TRANSIENT_SQLSTATE_CLASSES:
        return DATABASE_UNAVAILABLE_REASON
    if sqlstate is None:
        return DATABASE_REFUSED_REASON
    detail = _SQLSTATE_REASONS.get(sqlstate) or _SQLSTATE_CLASS_REASONS.get(sqlstate[:2])
    if detail is None:
        return DATABASE_REFUSED_REASON
    return f"{DATABASE_REFUSED_REASON}: {detail}"


def _row_failure_reason(exc: Exception) -> str:
    """The reason for a row that failed with `exc`, an exception that is neither an
    `HTTPException` nor a pydantic `ValidationError` (each has its own branch). It
    is chosen by the exception's class, never from its text."""
    if isinstance(exc, _RowReasonError):
        return str(exc)
    if isinstance(exc, json.JSONDecodeError):
        return _json_syntax_reason(exc)
    if isinstance(exc, DBAPIError):
        return _database_reason(exc)
    if isinstance(exc, SQLAlchemyError):
        logger.warning("bulk import row failed in the database layer: %s", type(exc).__name__)
        if isinstance(exc, PendingRollbackError):
            # The row loop rolls back after every failed row, so this arises only
            # when the session's connection is gone: the row never reached the database.
            return DATABASE_UNAVAILABLE_REASON
        return DATABASE_REFUSED_REASON
    logger.warning("bulk import row failed: %s", type(exc).__name__)
    return ROW_UNEXPECTED_REASON


def _http_reason(exc: HTTPException) -> str:
    """A service refusal's detail: fixed wording the create and update functions
    raise (`docs/specs/inventory.md` section 9). A detail that is not a string is
    not echoed."""
    if isinstance(exc.detail, str):
        return exc.detail
    return ROW_UNEXPECTED_REASON


def _text_cell(raw_row: dict[str, Any], field: str) -> str:
    """A reference cell, stripped; "" when absent, null, or empty. A JSON import's
    value that is not a string rejects the row with the column's name."""
    value = raw_row.get(field)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _RowReasonError(CELL_NOT_A_STRING_REASON.format(field=field))
    return value.strip()


def _reference_cell(raw_row: dict[str, Any], field: str, stored: Mapping[str, Any]) -> str:
    """The name a reference cell gives, "" when absent, null, or empty: as the row
    writes it when a `stored` name is exactly that, else stripped. A stored name may have
    an outer space, or be nothing but spaces (the API keeps both), and an export writes
    it as stored, so beside `Twin` and `Twin ` each name finds its own."""
    stripped = _text_cell(raw_row, field)
    written = raw_row.get(field)
    return written if written in stored else stripped


def _given_cell(raw_row: dict[str, Any], field: str) -> Any:
    """A cell's value, None when absent, null, or empty. Any other value, 0 and false in a
    JSON import included, is the schema's to judge, never read as "not given"."""
    value = raw_row.get(field)
    return None if value == "" else value


class _RowName(BaseModel):
    """A row's name, checked before the importer looks it up by name: a name holding
    a NUL character is a schema error naming the field, the one the create and update
    schemas give (INV-COL-2), rather than a lookup the database refuses."""

    name: ColumnText


class _RowTemplateType(BaseModel):
    """An update row's `template_type`, which `TemplateUpdate` does not have: a value that
    is no type is the schema error a create row's is."""

    template_type: TemplateType


def _row_shape_reason(raw_row: Any) -> str | None:
    """The fixed reject reason for an item the row loop cannot read, else None.

    Checked before anything reads the item. A `name` that is absent or null passes
    here and is rejected later as `missing required field: name`.
    """
    if not isinstance(raw_row, dict):
        return ROW_NOT_AN_OBJECT_REASON
    name = raw_row.get("name")
    if name is not None and not isinstance(name, str):
        return NAME_NOT_A_STRING_REASON
    return None


def _rejected(index: int, identity: str | None, reason: str) -> RowResult:
    return RowResult(row=index, action="reject", identity=identity, reason=reason)


async def _name_refusal(
    db: AsyncSession,
    model: type[Device] | type[DeviceTemplate],
    kind: str,
    name: str,
    differs_reason: str = NAME_DIFFERS_BY_OUTER_SPACE_REASON,
) -> str | None:
    """Why the row may not be written under its own `name`, or None when it may: a
    stored row has the name exactly as written, and is the one the row updates, or none
    has it with or without its outer spaces, and the row creates one. Only a name with an
    outer space costs a query here. `differs_reason` is the sentence for a name that only
    its outer spaces keep from a stored one."""
    trimmed = name.strip()
    if name == trimmed:
        return None if name else MISSING_NAME_REASON
    rows = await db.execute(select(model.name).where(model.name.in_((name, trimmed))))
    stored = set(rows.scalars())
    if name in stored:
        return None
    if not trimmed:
        return MISSING_NAME_REASON
    if trimmed in stored:
        return differs_reason.format(kind=kind, written=name, stored=trimmed)
    return None


async def _create_only_refusal(
    db: AsyncSession,
    model: type[Device] | type[DeviceTemplate],
    name: str,
    taken_detail: Callable[[str], str],
) -> str | None:
    """Why a create-only import may not create a `model` row under `name`, or None when
    no stored one has it: `taken_detail` is the sentence of the create route. A row that
    takes the name after this read is the insert's to refuse, with the same sentence."""
    taken = await db.scalar(select(model.id).where(model.name == name))
    return None if taken is None else taken_detail(name)


async def _refused_for_its_name(
    db: AsyncSession,
    index: int,
    name: str,
    model: type[Device] | type[DeviceTemplate],
    kind: str,
    taken_detail: Callable[[str], str],
    create_only: bool,
) -> RowResult | None:
    """The row rejected for its own `name`, or None when it may be written under it. The
    one place where the create-only mode judges a row, for devices and templates alike.
    It runs before the rest of the row is read, so in the mode a taken name gets one
    reason whatever else the row gets wrong."""
    _RowName(name=name)
    differs = CREATE_ONLY_NAME_DIFFERS_REASON if create_only else NAME_DIFFERS_BY_OUTER_SPACE_REASON
    refusal = await _name_refusal(db, model, kind, name, differs)
    if refusal is not None:
        return _rejected(index, name if name.strip() else None, refusal)
    if create_only:
        taken = await _create_only_refusal(db, model, name, taken_detail)
        if taken is not None:
            return _rejected(index, name, taken)
    return None


def _empty_report(dry_run: bool) -> BulkImportReport:
    return BulkImportReport(
        dry_run=dry_run,
        total=0,
        created=0,
        updated=0,
        skipped=0,
        rejected=0,
        rows=[],
    )


def _tally(report: BulkImportReport) -> BulkImportReport:
    report.total = len(report.rows)
    report.created = sum(1 for r in report.rows if r.action == "create")
    report.updated = sum(1 for r in report.rows if r.action == "update")
    report.skipped = sum(1 for r in report.rows if r.action == "skip")
    report.rejected = sum(1 for r in report.rows if r.action == "reject")
    return report


# Export ---------------------------------------------------------------------


def device_to_record(device: Device) -> dict[str, Any]:
    """Serialize a device to an instance-portable record.

    The template reference is emitted as `template_name`, not the raw
    `template_id`, so the record imports into another instance whose template
    UUIDs differ.
    """
    return {
        "name": device.name,
        "template_name": device.template.name if device.template else None,
        "topology_type": device.topology_type.value
        if hasattr(device.topology_type, "value")
        else device.topology_type,
        "status": device.status.value if hasattr(device.status, "value") else device.status,
        "field_data": device.field_data or {},
        "poll_interval_seconds": device.poll_interval_seconds,
    }


def exportable_device_records(
    rows: list[tuple[uuid.UUID, dict[str, Any]]],
) -> tuple[list[dict[str, Any]], int]:
    """The device export's records, in the order given, each `(device id, record)`
    pair's record kept exactly when its `field_data` nests at most
    `JSON_OBJECT_MAX_DEPTH` levels, and the number of records left out, which the
    export answers in its `X-Export-Skipped` header (INV-BULK-29, issue #1857).

    A deeper `field_data`, which only a row stored before issue #1842 can hold, is
    left out with its whole record, never answered emptied or with keys left out: an
    import of the file would replace the stored value with a partial one (INV-BULK-12),
    and the importer refuses such a value anyway (INV-COL-7). One WARNING per left-out
    device names it by id, never its content. Runs on the export's bulk worker thread
    with its render (`_export_response`), so the walk does not hold the event loop."""
    kept: list[dict[str, Any]] = []
    for device_id, record in rows:
        if nested_deeper_than(record["field_data"], JSON_OBJECT_MAX_DEPTH):
            logger.warning(
                "Device %s stores a field_data nested deeper than %d levels; "
                "left out of the export",
                device_id,
                JSON_OBJECT_MAX_DEPTH,
                extra={"action": "device_left_out_of_export", "device_id": str(device_id)},
            )
            continue
        kept.append(record)
    return kept, len(rows) - len(kept)


def template_to_record(
    template: DeviceTemplate,
    hypervisor_names: Mapping[uuid.UUID, str] | None = None,
    port_template_names: Mapping[uuid.UUID, str] | None = None,
) -> dict[str, Any]:
    """Serialize a template to an instance-portable record.

    The driver reference is emitted as `driver_name`, not the raw `driver_id`,
    and a dynamic template's hypervisor as `hypervisor_name` (issue #1024),
    resolved through `hypervisor_names` (id to name, built once by the
    exporter), so a dynamic template round-trips into another instance. The
    port template it names (INV-TPL-36) is `port_template_name`, resolved the
    same way through `port_template_names`; null when it names none.
    """
    return {
        "name": template.name,
        "template_type": template.template_type,
        "driver_name": template.driver.name if template.driver else None,
        "hypervisor_name": (hypervisor_names or {}).get(template.hypervisor_id),
        "port_template_name": (port_template_names or {}).get(template.port_template_id),
        "exclusive": template.exclusive,
        "icon": template.icon,
        "description": template.description,
        "vendor": template.vendor,
        "model": template.model,
        "part_number": template.part_number,
        "sections": template.sections or [],
        "poll_interval_seconds": template.poll_interval_seconds,
    }


def records_to_csv(
    records: list[dict[str, Any]], columns: list[str], text_columns: set[str] | None = None
) -> str:
    """Render records as CSV. `text_columns` (issue #910) names the columns to
    run through `csv_safe_cell`: free text that a caller other than the
    exporting admin may have written (a device name, a template's
    driver_name/description/vendor/model/...), never a JSON blob, a fixed
    enumeration, or a formatted number/bool.
    """
    text_columns = text_columns or set()
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for rec in records:
        row = {}
        for col in columns:
            value = rec.get(col)
            if isinstance(value, (dict, list)):
                row[col] = json.dumps(value)
            elif value is None:
                row[col] = ""
            elif col in text_columns:
                row[col] = csv_safe_cell(value)
            else:
                row[col] = value
        writer.writerow(row)
    return out.getvalue()


def records_to_json(records: list[dict[str, Any]], resource: str) -> str:
    return json.dumps({"resource": resource, "version": 1, "items": records}, indent=2)


# Import parsing -------------------------------------------------------------


def _parse_csv(
    raw: str, columns: list[str], text_columns: set[str] | None = None
) -> list[dict[str, Any]]:
    # read_csv_rows (issue #1574) reads every line ending, lifts the field limit for
    # the read, and answers 422 for anything the csv module still refuses.
    text_columns = text_columns or set()
    rows: list[dict[str, Any]] = []
    for row in read_csv_rows(raw):
        # Strip the columns we do not recognize; keep the recognized ones.
        # A text_columns cell gets csv_unsafe_cell (issue #910), the inverse
        # of the csv_safe_cell neutralization records_to_csv applies, so an
        # exported name like "=1+1" round-trips through import unchanged.
        rows.append(
            {k: (csv_unsafe_cell(row.get(k)) if k in text_columns else row.get(k)) for k in columns}
        )
    return rows


def _load_json(raw: str) -> Any:
    """An uploaded JSON document, with the 422 of each kind that cannot be read."""
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as exc:
        # The decoder's message names a position, never the file's content.
        raise HTTPException(status_code=422, detail=f"Invalid JSON: {exc}") from exc
    except (ValueError, RecursionError):
        raise HTTPException(status_code=422, detail=IMPORT_JSON_UNREADABLE_DETAIL) from None
    if holds_lone_surrogate(doc):
        raise HTTPException(status_code=422, detail=IMPORT_NOT_TEXT_DETAIL)
    return doc


def _parse_json(raw: str) -> list[dict[str, Any]]:
    doc = _load_json(raw)
    if isinstance(doc, dict) and "items" in doc:
        items = doc["items"]
    elif isinstance(doc, list):
        items = doc
    else:
        raise HTTPException(
            status_code=422,
            detail="JSON import must be a list of records or an object with an 'items' list",
        )
    if not isinstance(items, list):
        raise HTTPException(status_code=422, detail="'items' must be a list")
    return items


def _import_text(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        # A file saved in a legacy encoding (Latin-1, Windows-1252) is a client
        # input error, not a server fault (issue #1022).
        raise HTTPException(
            status_code=422,
            detail="Import file must be UTF-8 encoded; re-save it as UTF-8 and retry",
        ) from exc


def parse_import(
    raw: bytes, fmt: str, columns: list[str], text_columns: set[str] | None = None
) -> list[dict[str, Any]]:
    text = _import_text(raw)
    if fmt == "csv":
        # text_columns applies only to CSV: a JSON import was never run
        # through csv_safe_cell on export, so it carries no quote to strip.
        return _parse_csv(text, columns, text_columns)
    if fmt == "json":
        return _parse_json(text)
    raise HTTPException(status_code=422, detail="format must be 'csv' or 'json'")


class _DecodedCell:
    """A JSON cell already decoded on the parse thread (issue #1417): the value
    `_coerce_json_cell` returned for it there, or the reason `_row_failure_reason`
    chose for the exception it raised. `_coerce_json_cell` hands the value back, or
    raises `_CellDecodeError` with that reason, when the row loop reaches the cell,
    so the row's outcome and reason are the ones an on-loop decode gave. It keeps the
    reason, never the exception: an exception's traceback holds the decoding frame,
    which holds every row, so each failed cell would keep the whole upload alive in
    a reference cycle until the garbage collector found it. It equals neither None
    nor "", as the non-empty text it stands for does not."""

    __slots__ = ("reason", "value")

    def __init__(self, value: Any, reason: str | None) -> None:
        self.value = value
        self.reason = reason


class _CellDecodeError(_RowReasonError):
    """Raised where the row loop reads a cell whose decode failed on the parse
    thread. Its text is the reason chosen for that decode's exception, and the row
    loop rejects the row with it as it would have rejected the original."""


def _decode_json_cells(rows: list[Any], column: str, default: Any) -> None:
    """Decode, in place, each object row's non-empty text in `column` into a
    `_DecodedCell` (issue #1417). Runs on the parse thread with the file parse, so a
    cell as large as the file is not decoded on the event loop. Any other value
    (absent, null, empty, a native object or list, a number) is left for the row
    loop, which reads it without a parse. A failed decode keeps only its reason
    (`_row_failure_reason`), one string object for each distinct reason, so a file
    of identical bad cells holds one reason, not one per row."""
    reasons: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        value = row.get(column)
        if not isinstance(value, str) or value == "":
            continue
        try:
            row[column] = _DecodedCell(_coerce_json_cell(value, default), None)
        except Exception as exc:  # its reason is raised again where the loop reads it
            reason = _row_failure_reason(exc)
            row[column] = _DecodedCell(None, reasons.setdefault(reason, reason))


def _coerce_json_cell(value: Any, default: Any) -> Any:
    """Decode a CSV cell that carries JSON (field_data, sections).

    JSON import passes through native objects; CSV import passes a string we
    json.loads. An empty cell yields the supplied default. A cell the parser
    refuses for its depth or an over-long integer raises `_RowReasonError` with the
    fixed JSON_CELL_UNREADABLE_REASON (issue #1511); a syntax error keeps the
    decoder's own message, which names a position, never the cell's content. A
    value that is neither text, an object, nor a list raises the fixed
    JSON_CELL_NOT_JSON_REASON. A cell already decoded on the parse thread
    (`_DecodedCell`, issue #1417) gives back that decode's value, or raises
    `_CellDecodeError` with its reason.
    """
    if isinstance(value, _DecodedCell):
        if value.reason is not None:
            raise _CellDecodeError(value.reason)
        return value.value
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str):
        raise _RowReasonError(JSON_CELL_NOT_JSON_REASON)
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        raise
    except (ValueError, RecursionError):
        raise _RowReasonError(JSON_CELL_UNREADABLE_REASON) from None
    if holds_lone_surrogate(parsed):
        raise _RowReasonError(JSON_CELL_NOT_TEXT_REASON)
    return parsed


def _coerce_int(value: Any) -> int | None:
    """The poll interval cell of a device or template row as an integer: a whole number
    or integer text. Anything else rejects the row with the fixed
    POLL_NOT_A_WHOLE_NUMBER_REASON, never `int`'s message, which quotes the cell. A JSON
    number with a fraction is refused too: cut to a whole number, the row would be
    reported as written while another value was stored (issues #2336 and #2397)."""
    if value is None or value == "":
        return None
    if isinstance(value, float) and not value.is_integer():
        raise _RowReasonError(POLL_NOT_A_WHOLE_NUMBER_REASON)
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        raise _RowReasonError(POLL_NOT_A_WHOLE_NUMBER_REASON) from None


_TRUE_WORDS = frozenset({"1", "true", "yes", "y"})
_FALSE_WORDS = frozenset({"0", "false", "no", "n"})


def _coerce_bool(value: Any, default: bool) -> bool:
    """The `exclusive` cell as a boolean, `default` when it is absent, null, or empty. A
    CSV export writes `True` and `False`. A value that is none of the words rejects the
    row: read as false, a mistyped cell would share the template (issue #2397)."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    word = str(value).strip().lower()
    if word in _TRUE_WORDS:
        return True
    if word in _FALSE_WORDS:
        return False
    raise _RowReasonError(EXCLUSIVE_NOT_A_BOOLEAN_REASON)


def _validation_reason(exc: ValidationError) -> str:
    """A row-rejection reason for a schema error: each failing field by name.

    str(ValidationError) carries the rejected input value, which for a device
    row is its whole field_data (credentials included), plus a documentation
    URL. The reason keeps only the field path and the message.
    """
    parts = []
    for err in exc.errors(include_input=False, include_url=False):
        loc = ".".join(str(p) for p in err["loc"]) or "row"
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)


# Import: devices ------------------------------------------------------------


def _decode_device_cells(rows: list[Any]) -> None:
    _decode_json_cells(rows, "field_data", {})


def _read_device_import(raw: bytes, fmt: str) -> list[Any]:
    """The device file parsed and its `field_data` cells decoded: the import's CPU
    work, run on a bulk worker thread (issue #1417)."""
    rows = parse_import(raw, fmt, DEVICE_CSV_COLUMNS, DEVICE_CSV_TEXT_COLUMNS)
    _decode_device_cells(rows)
    return rows


async def import_devices(
    db: AsyncSession,
    raw: bytes,
    fmt: str,
    dry_run: bool,
    actor_id: uuid.UUID | None,
    actor_name: str | None,
    create_only: bool = False,
    template_read: TemplateRead | None = None,
) -> BulkImportReport:
    """Import a device file. With `create_only` a row whose name a stored device has is
    rejected and changes nothing, where it would otherwise update that device. With
    `template_read` a row is written only on that template, and only while it is as its
    sender read it."""
    rows = await run_bulk_work(_read_device_import, raw, fmt)
    if dry_run:
        async with rehearsal_session(db, REHEARSAL_TURN) as rehearsal:
            report = await _import_device_rows(
                rehearsal, rows, actor_id, actor_name, create_only, template_read=template_read
            )
    else:
        report = await _import_device_rows(
            db, rows, actor_id, actor_name, create_only, template_read=template_read
        )
    report.dry_run = dry_run
    return report


def _device_create(
    raw_row: dict[str, Any], name: str, template_id: uuid.UUID, field_data: Any, poll: int | None
) -> DeviceCreate:
    """The device a row creates. Only an absent, null, or empty status is the default: any
    other value that is not a status, 0 and false included, is the schema's to refuse."""
    status = raw_row.get("status")
    return DeviceCreate(
        name=name,
        template_id=template_id,
        topology_type=raw_row.get("topology_type"),
        status="AVAILABLE" if status in (None, "") else status,
        field_data=field_data,
        poll_interval_seconds=poll,
    )


def _device_update(raw_row: dict[str, Any], field_data: Any, poll: int | None) -> DeviceUpdate:
    """The update a row makes of the device it matched.

    A column the row omits, or leaves empty, is left out, as the template importer does
    (issue #283), so update_device's exclude_unset keeps the stored value. Passing every
    field explicitly overwrote omitted field_data with {} (credentials included), cleared
    the poll interval, and sent null into NOT NULL columns (issue #1016).

    The name is the stored one, so it is not part of the update: a device whose stored
    name is blank can still be updated under it."""
    update_kwargs: dict[str, Any] = {}
    for field in ("topology_type", "status"):
        value = raw_row.get(field)
        if value not in (None, ""):
            update_kwargs[field] = value
    if raw_row.get("field_data") not in (None, ""):
        update_kwargs["field_data"] = field_data
    if poll is not None:
        update_kwargs["poll_interval_seconds"] = poll
    return DeviceUpdate(**update_kwargs)


async def _device_named(db: AsyncSession, name: str) -> Device | None:
    return (await db.execute(select(Device).where(Device.name == name))).scalar_one_or_none()


def _no_template_reason(name: str, template_ids_by_name: Mapping[str, uuid.UUID | None]) -> str:
    """Why a device row's `template_name` gives no template to create the device on."""
    if name in template_ids_by_name:
        return TEMPLATE_REFUSED_REASON.format(name=name)
    return f"template not found by name: {name!r}"


async def _hold_template_as_read(
    db: AsyncSession, read: TemplateRead, name: str, named_id: uuid.UUID | None
) -> uuid.UUID:
    """The id of the template the import was made from, when a row that names `name`, the
    template `named_id`, may be written on it; else the row's refusal is raised. THE one
    judgment of it.

    It is made in the row's own transaction, on the row of the template read `FOR SHARE`,
    which waits for a change that is under way and then reads what it left; the next change
    waits until the row's transaction has ended. `populate_existing` puts what was read in the
    place of what this session loaded for an earlier row, so the create or the update that
    follows reads the fields that were judged. SQLite has no row locks and ignores the
    clause."""
    result = await db.execute(
        select(DeviceTemplate)
        .where(DeviceTemplate.id == read.id)
        .with_for_update(read=True, of=DeviceTemplate)
        .execution_options(populate_existing=True)
    )
    template = result.scalar_one_or_none()
    if template is None:
        raise _RowReasonError(TEMPLATE_GONE_REASON.format(name=name))
    if to_utc_instant(template.updated_at) != read.updated_at:
        raise _RowReasonError(TEMPLATE_CHANGED_REASON.format(name=name))
    if template.id != named_id:
        raise _RowReasonError(ANOTHER_TEMPLATE_READ_REASON.format(name=name))
    return template.id


async def _import_device_row(
    db: AsyncSession,
    index: int,
    raw_row: dict[str, Any],
    name: str,
    template_ids_by_name: Mapping[str, uuid.UUID | None],
    actor_id: uuid.UUID | None,
    actor_name: str | None,
    create_only: bool,
    template_read: TemplateRead | None,
) -> RowResult:
    """One device row's outcome. A row that fails in the schema, in the create or update
    function, or in the database raises, and the row loop rolls it back and names it. So does
    every refusal after `_hold_template_as_read`, which lets go of the template at once. A
    name `template_ids_by_name` holds without an id is a template the same file refused."""
    refused = await _refused_for_its_name(
        db, index, name, Device, "device", device_name_taken_detail, create_only
    )
    if refused is not None:
        return refused

    template_name = _reference_cell(raw_row, "template_name", template_ids_by_name)
    if not template_name:
        return _rejected(index, name, "missing required field: template_name")
    template_id = template_ids_by_name.get(template_name)
    if template_read is not None:
        template_id = await _hold_template_as_read(db, template_read, template_name, template_id)
    if template_id is None:
        return _rejected(index, name, _no_template_reason(template_name, template_ids_by_name))

    field_data = _coerce_json_cell(raw_row.get("field_data"), {})
    poll = _coerce_int(raw_row.get("poll_interval_seconds"))

    # A create-only row never looks for a device to update: one that took the name after
    # the judgment above would be found here, and overwritten.
    existing = None if create_only else await _device_named(db, name)

    if existing is None:
        # A new device needs a topology type (a NOT NULL column with no default); name
        # the missing column rather than let the schema report an enum mismatch on None
        # (issue #1016).
        if raw_row.get("topology_type") in (None, ""):
            raise _RowReasonError("missing required field: topology_type")
        create = _device_create(raw_row, name, template_id, field_data, poll)
        await create_device(db, create, created_by=actor_id, created_by_name=actor_name)
        return RowResult(row=index, action="create", identity=name)

    if existing.template_id != template_id:
        reason = DEVICE_ON_ANOTHER_TEMPLATE_REASON.format(
            stored=existing.template.name, named=template_name
        )
        raise _RowReasonError(reason)

    update = _device_update(raw_row, field_data, poll)
    updated = await update_device(
        db, existing.id, update, modified_by=actor_id, modified_by_name=actor_name
    )
    if updated is None:
        # Another request deleted the device after the lookup above: the row is refused
        # with the create path's detail for the same case.
        raise HTTPException(status_code=404, detail="Device not found")
    return RowResult(row=index, action="update", identity=name)


async def _import_device_rows(
    db: AsyncSession,
    rows: list[dict[str, Any]],
    actor_id: uuid.UUID | None,
    actor_name: str | None,
    create_only: bool,
    refused_templates: Collection[str] = (),
    template_read: TemplateRead | None = None,
) -> BulkImportReport:
    """Run every device row through the real create/update path on `db`
    (the request session, or a rehearsal session for a dry run). A row that names one of
    `refused_templates` is rejected, also when a stored template has the name; only
    `rehearse_import` gives any."""
    report = _empty_report(False)

    # Build a name -> template-id map once so reference resolution is O(1) per
    # row and does not issue a query per row. We store the plain id, not the ORM
    # instance: a per-row rollback (in the except branches below) expires every
    # instance in the session identity map, so a cached ORM object read on a
    # later row would trigger an implicit async lazy-refresh and raise. Only the
    # id is needed downstream, so this sidesteps the problem entirely.
    template_rows = (await db.execute(select(DeviceTemplate))).scalars().all()
    template_ids_by_name: dict[str, uuid.UUID | None] = {t.name: t.id for t in template_rows}
    template_ids_by_name.update(dict.fromkeys(refused_templates))

    for index, raw_row in enumerate(rows):
        shape_reason = _row_shape_reason(raw_row)
        if shape_reason is not None:
            report.rows.append(_rejected(index, None, shape_reason))
            continue
        name = raw_row.get("name") or ""
        try:
            result = await _import_device_row(
                db,
                index,
                raw_row,
                name,
                template_ids_by_name,
                actor_id,
                actor_name,
                create_only,
                template_read,
            )
        except HTTPException as exc:
            await db.rollback()
            result = _rejected(index, name or None, _http_reason(exc))
        except ValidationError as exc:
            await db.rollback()
            result = _rejected(index, name or None, _validation_reason(exc))
        except Exception as exc:
            await db.rollback()
            result = _rejected(index, name or None, _row_failure_reason(exc))
        report.rows.append(result)

    return _tally(report)


# Import: templates ----------------------------------------------------------


def _decode_template_cells(rows: list[Any]) -> None:
    _decode_json_cells(rows, "sections", [])


def _read_template_import(raw: bytes, fmt: str) -> list[Any]:
    """The template file parsed and its `sections` cells decoded: the import's CPU
    work, run on a bulk worker thread (issue #1417)."""
    rows = parse_import(raw, fmt, TEMPLATE_CSV_COLUMNS, TEMPLATE_CSV_TEXT_COLUMNS)
    _decode_template_cells(rows)
    return rows


async def import_templates(
    db: AsyncSession,
    raw: bytes,
    fmt: str,
    dry_run: bool,
    actor_id: uuid.UUID,
    create_only: bool = False,
) -> BulkImportReport:
    """Import a template file. With `create_only` a row whose name a stored template has is
    rejected and changes nothing, where it would otherwise update that template."""
    rows = await run_bulk_work(_read_template_import, raw, fmt)
    if dry_run:
        async with rehearsal_session(db, REHEARSAL_TURN) as rehearsal:
            report = await _import_template_rows(rehearsal, rows, actor_id, create_only)
    else:
        report = await _import_template_rows(db, rows, actor_id, create_only)
    report.dry_run = dry_run
    return report


def _template_update(
    raw_row: dict[str, Any],
    stored_type: str,
    references: Mapping[str, uuid.UUID | None],
    sections: Any,
    poll: int | None,
) -> TemplateUpdate:
    """The update a row makes of the template it matched, which holds every value the row
    carries once it is written (issue #2397). The type cannot change after the create, so
    a row that carries another one is refused, never written without it.

    A field the row does not give is left out, so update_template's exclude_unset keeps
    the stored value: None in its place would overwrite it, and for the NOT NULL columns
    (vendor, model, sections) fail the constraint and reject an otherwise valid update
    (issue #283). An empty `sections` list is "not given" too: an export writes one for a
    template that has none, and its file imported back unchanged is an update.

    The row's name is the stored one, so it is not part of the update: a template whose
    stored name is blank can still be updated under it."""
    if _given_cell(raw_row, "template_type") is not None:
        named_type = _RowTemplateType(template_type=raw_row["template_type"]).template_type
        if named_type != stored_type:
            raise _RowReasonError(
                TEMPLATE_OF_ANOTHER_TYPE_REASON.format(stored=stored_type, named=named_type)
            )
    update_kwargs: dict[str, Any] = {k: v for k, v in references.items() if v is not None}
    if _given_cell(raw_row, "exclusive") is not None:
        update_kwargs["exclusive"] = _coerce_bool(raw_row["exclusive"], True)
    for field in ("icon", "description", "vendor", "model", "part_number"):
        value = _given_cell(raw_row, field)
        if value is not None:
            update_kwargs[field] = value
    # Anything but an empty list, an empty object included, is the schema's to judge.
    if sections != []:
        update_kwargs["sections"] = sections
    if poll is not None:
        update_kwargs["poll_interval_seconds"] = poll
    return TemplateUpdate(**update_kwargs)


async def _template_named(db: AsyncSession, name: str) -> DeviceTemplate | None:
    stmt = select(DeviceTemplate).where(DeviceTemplate.name == name)
    return (await db.execute(stmt)).scalar_one_or_none()


# What a template row names by name, with the field of the template each fills.
TEMPLATE_REFERENCES = {
    "driver_name": ("driver", "driver_id"),
    "hypervisor_name": ("hypervisor", "hypervisor_id"),
    "port_template_name": ("port template", "port_template_id"),
}


def _template_references(
    raw_row: dict[str, Any], ids_by_name: Mapping[str, Mapping[str, uuid.UUID]]
) -> tuple[dict[str, uuid.UUID | None], str | None]:
    """The ids of what the row names, None for a cell it does not give, by the template's
    field; and the reason the row is rejected for, when a name it gives is not stored."""
    references: dict[str, uuid.UUID | None] = {}
    for column, (kind, field) in TEMPLATE_REFERENCES.items():
        stored = ids_by_name[column]
        named = _reference_cell(raw_row, column, stored)
        if named and named not in stored:
            return {}, f"{kind} not found by name: {named!r}"
        references[field] = stored[named] if named else None
    return references, None


async def _import_template_row(
    db: AsyncSession,
    index: int,
    raw_row: dict[str, Any],
    name: str,
    ids_by_name: Mapping[str, Mapping[str, uuid.UUID]],
    actor_id: uuid.UUID,
    create_only: bool,
) -> RowResult:
    """One template row's outcome. A row that fails in the schema, in the create or update
    function, or in the database raises, and the row loop rolls it back and names it."""
    refused = await _refused_for_its_name(
        db, index, name, DeviceTemplate, "template", template_name_taken_detail, create_only
    )
    if refused is not None:
        return refused

    references, unknown = _template_references(raw_row, ids_by_name)
    if unknown is not None:
        return _rejected(index, name, unknown)

    sections = _coerce_json_cell(raw_row.get("sections"), [])
    poll = _coerce_int(raw_row.get("poll_interval_seconds"))
    template_type = _given_cell(raw_row, "template_type")
    exclusive = _coerce_bool(raw_row.get("exclusive"), True)

    # A create-only row never looks for a template to update, as a device row does not.
    existing = None if create_only else await _template_named(db, name)

    if existing is None:
        create = TemplateCreate(
            name=name,
            template_type="device" if template_type is None else template_type,
            **references,
            exclusive=exclusive,
            icon=_given_cell(raw_row, "icon"),
            description=_given_cell(raw_row, "description"),
            vendor=_given_cell(raw_row, "vendor"),
            model=_given_cell(raw_row, "model"),
            part_number=_given_cell(raw_row, "part_number"),
            sections=sections,
            poll_interval_seconds=poll,
        )
        await create_template(db, create, created_by=actor_id)
        return RowResult(row=index, action="create", identity=name)

    update = _template_update(raw_row, existing.template_type, references, sections, poll)
    updated = await update_template(db, existing.id, update, modified_by=actor_id)
    if updated is None:
        # Another request deleted the template after the lookup above: the row is refused
        # with the create path's detail for the same case.
        raise HTTPException(status_code=404, detail="Template not found")
    return RowResult(row=index, action="update", identity=name)


def _import_order(rows: list[Any]) -> list[int]:
    """The order in which the template rows are written: a port template another row names
    (`port_template_name`) goes before the rest, since the row that names it must find it
    stored, and a file lists the two in any order (an export sorts by name). Rows of one
    name keep their order, and a file with no such cell is written as it stands."""
    named: set[str] = set()
    for row in rows:
        cell = row.get("port_template_name") if isinstance(row, dict) else None
        if isinstance(cell, str) and cell:
            named |= {cell, cell.strip()}
    first = [
        index
        for index, row in enumerate(rows)
        if isinstance(row, dict) and isinstance(row.get("name"), str) and row["name"] in named
    ]
    return first + sorted(set(range(len(rows))) - set(first))


async def _port_template_ids_by_name(db: AsyncSession) -> dict[str, uuid.UUID]:
    stmt = select(DeviceTemplate.name, DeviceTemplate.id).where(
        DeviceTemplate.template_type == "port"
    )
    return {name: template_id for name, template_id in await db.execute(stmt)}


async def _import_template_rows(
    db: AsyncSession,
    rows: list[dict[str, Any]],
    actor_id: uuid.UUID,
    create_only: bool,
) -> BulkImportReport:
    """Run every template row through the real create/update path on `db`
    (the request session, or a rehearsal session for a dry run)."""
    report = _empty_report(False)

    # Store the plain driver id, not the ORM instance: a per-row rollback below
    # expires every session-cached instance, so reading an attribute off a
    # cached ORM object on a later row would trigger an async lazy-refresh and
    # raise. Only the id is needed downstream.
    driver_rows = (await db.execute(select(DriverPackage))).scalars().all()
    ids_by_name = {"driver_name": {d.name: d.id for d in driver_rows}}
    # issue #1024: a dynamic template's hypervisor resolves by name the same way.
    hypervisor_rows = (await db.execute(select(Hypervisor.name, Hypervisor.id))).all()
    ids_by_name["hypervisor_name"] = {hv_name: hv_id for hv_name, hv_id in hypervisor_rows}
    ids_by_name["port_template_name"] = {}

    for index in _import_order(rows):
        raw_row = rows[index]
        shape_reason = _row_shape_reason(raw_row)
        if shape_reason is not None:
            report.rows.append(_rejected(index, None, shape_reason))
            continue
        name = raw_row.get("name") or ""
        try:
            if _given_cell(raw_row, "port_template_name") is not None:
                # Read for the row: one before it may have created the one it names.
                ids_by_name["port_template_name"] = await _port_template_ids_by_name(db)
            result = await _import_template_row(
                db,
                index,
                raw_row,
                name,
                ids_by_name,
                actor_id,
                create_only,
            )
        except HTTPException as exc:
            await db.rollback()
            result = _rejected(index, name or None, _http_reason(exc))
        except ValidationError as exc:
            await db.rollback()
            result = _rejected(index, name or None, _validation_reason(exc))
        except Exception as exc:
            await db.rollback()
            result = _rejected(index, name or None, _row_failure_reason(exc))
        report.rows.append(result)

    report.rows.sort(key=lambda result: result.row)
    return _tally(report)


# Rehearsal: templates and the devices that use them ---------------------------


def _read_rehearsal(raw: bytes) -> tuple[list[Any], list[Any]]:
    """The templates and the devices of a rehearsal's document, read as a JSON import of
    each reads its rows: the CPU work, run on a bulk worker thread."""
    doc = _load_json(_import_text(raw))
    if not isinstance(doc, dict):
        raise HTTPException(status_code=422, detail=REHEARSAL_SHAPE_DETAIL)
    templates, devices = doc.get("templates"), doc.get("devices")
    if not isinstance(templates, list) or not isinstance(devices, list):
        raise HTTPException(status_code=422, detail=REHEARSAL_SHAPE_DETAIL)
    _decode_template_cells(templates)
    _decode_device_cells(devices)
    return templates, devices


def _refused_names(report: BulkImportReport) -> set[str]:
    """The names under which rows of the report were rejected and none created."""
    by_action = {
        action: {row.identity for row in report.rows if row.action == action and row.identity}
        for action in ("reject", "create")
    }
    return by_action["reject"] - by_action["create"]


async def rehearse_import(
    db: AsyncSession, raw: bytes, actor_id: uuid.UUID, actor_name: str | None
) -> BulkRehearsalReport:
    """What a create-only import of the document's templates, and then one of its devices,
    would report. Nothing is written, and there is no committing form of this function.

    The one difference to the two imports: a device row whose template's own row was
    rejected is rejected for that, where the import would find a stored template of the
    name, or none. It then creates nothing, so a later row can take its device name, which it
    could not where the import created the refused row."""
    templates, devices = await run_bulk_work(_read_rehearsal, raw)
    async with rehearsal_session(db, REHEARSAL_TURN) as rehearsal:
        template_report = await _import_template_rows(
            rehearsal, templates, actor_id, create_only=True
        )
        device_report = await _import_device_rows(
            rehearsal,
            devices,
            actor_id,
            actor_name,
            create_only=True,
            refused_templates=_refused_names(template_report),
        )
    template_report.dry_run = device_report.dry_run = True
    return BulkRehearsalReport(templates=template_report, devices=device_report)
