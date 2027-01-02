"""Bulk import and export of topologies.

A topology export is its canvas (nodes plus edges). Because device references
inside a canvas are raw UUIDs that will not match across instances, export
replaces each `node.data.device.id` by the name the device has now, read from inventory
by its id (issue #2442): the canvas holds only the name it had when it was saved, which
another device may have since. Import resolves those names back to
the target instance's device ids over HTTP to the inventory service, runs the
existing build_adjacency_graph / validate path so an imported topology with an
unreachable edge is rejected exactly as an interactively drawn one is, then creates
or updates the topology the row names.

Which topology that is (issue #2382): a row updates only the topology it came from,
or none. The export carries each topology's id, and a row with an id names that
topology and no other; a row without one names a topology by its name, exactly as the
file writes it. `_row_target` holds the whole rule, `_file_refusals` the part that
only the file decides. A row that says what the export says of the stored topology
writes nothing (`_row_changes_canvas`).

An update is guarded like PUT /topologies/{id}: only the topology's creator or an
admin may update it, so a row naming another user's topology is rejected (issue
#464), and a topology held by another user's active reservation is not rewired, its
row is rejected instead (admins bypass, matching the PUT).

Per-row error handling means one bad topology is rejected with a reason without
aborting the batch. CSV records of one name commit together, since a rejected
line may belong to another record of its name (issue #2497). A dry_run import
is a full rehearsal (issue #1064). Every row runs through the same checks and
writes as a committing import, on a
`herd_common.rehearsal.rehearsal_session` whose outer transaction is always
rolled back, so a later row sees an earlier row's write and nothing is kept. Dry runs
take turns, so one never refuses a row of another (issue #2600).

Visibility (issue #908): the internal resolve-by-name call to inventory stays
unfiltered (it still answers "does this name exist anywhere", the contract
POST /devices/resolve-by-name has always had); the filtering for a non-admin
caller happens here, in cabling, once per request, via `resolve_caller_visibility`
(issue #763's shared helper: admin means no filter, an unanswerable lookup fails
closed with a 503). A name that resolves to a device outside the caller's
visible set is folded into that row's "unresolved device names" list, the exact
reason and outcome an unresolvable name already produces, so a hidden device and
a nonexistent one are indistinguishable. As a second, independent layer,
`redact_invisible_device_nodes` runs on the rewritten canvas before validation, so
a device reference that bypassed name resolution entirely (a raw `id` carried in
`data.device` with no `name`) still cannot reach the L3 pass or the edge pass as
anything but the existing `missing_device` reason. CSV import shares this same
path: it parses into the identical canvas shape before `import_topologies` runs.

Off the event loop (issue #1417): an import's decode, CSV or JSON parse, lone
surrogate scan, and the shape check and device-name collection over every record
run on a worker thread through `herd_common.bulk_work.run_bulk_work`
(`_read_import`), before the visibility lookup and the first query; an export's
records and body are built the same way (`render_export`). Each row's canvas
rewrite, validation, and writes stay on the event loop in the request's session,
as an interactive topology save's do.
"""

import copy
import csv
import io
import json
import logging
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from contextlib import AsyncExitStack
from typing import Any

from fastapi import HTTPException
from herd_common.bulk_work import run_bulk_work
from herd_common.csv_import import read_csv_rows
from herd_common.csv_safety import csv_safe_cell, csv_unsafe_cell
from herd_common.rehearsal import rehearsal_session, savepoint_connection
from herd_common.upstream_body import UpstreamBodyUnusable
from herd_common.validation_errors import holds_lone_surrogate
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.models.topology import Topology, TopologyVersion
from app.schemas._types import NAME_MAX_LENGTH
from app.schemas.bulk import BulkImportReport, RowResult
from app.schemas.topology import TopologyValidationResponse
from app.services.canvas_nodes import (
    canvas_save_changed,
    is_element_node,
    redact_invisible_device_nodes,
    strip_device_nodes,
)
from app.services.canvas_shape import canvas_problem, stored_canvas_readable
from app.services.device_resolver import resolve_device_names
from app.services.device_types import DeviceTypesUnavailable, fetch_device_names
from app.services.reservation_guard import find_blocking_reservations
from app.services.version_service import commit_with_new_version
from app.services.visible_devices import resolve_caller_visibility

logger = logging.getLogger(__name__)

# A JSON import file holding a lone surrogate (an escape such as \ud800 with no pair):
# a value no response, database write, or later read can encode.
IMPORT_NOT_TEXT_DETAIL = (
    "Import file holds a lone surrogate escape, which is not valid text; fix it and retry"
)

# An import file that is not UTF-8 (Latin-1, Windows-1252): a client input error, the
# same answer inventory's importers give (issue #1022).
IMPORT_NOT_UTF8_DETAIL = "Import file must be UTF-8 encoded; re-save it as UTF-8 and retry"

# A JSON import file that `json.loads` refuses for its shape rather than its syntax
# (issue #1511): nested deeper than the C parser's recursion budget (RecursionError),
# or holding an integer literal longer than Python's integer string conversion limit,
# 4,300 digits (a ValueError that is not a JSONDecodeError). The answer is fixed and
# names no part of the file or the exception; inventory's importers give the same one.
IMPORT_JSON_UNREADABLE_DETAIL = (
    "Invalid JSON: the document is nested too deeply or holds a number too long to read"
)

# A JSON import item the importer cannot read (issue #1573): an item that is not an
# object, a `name` that is not a string, or a canvas that does not have the shape
# every canvas reader assumes (`canvas_shape.canvas_problem`; TOPO-BULK-21 lists which
# of these answered 500 before and which were read as absent). Such an item is a
# rejected row with a fixed reason, `<field>: <message>` naming the path and never a
# value, and the other rows are judged on their own. A CSV import builds every record
# itself, so it never meets one.
ROW_NOT_AN_OBJECT_REASON = "row is not an object"
NAME_NOT_A_STRING_REASON = "name: must be a string"
# A topology name the topology routes would refuse (`NAME_MAX_LENGTH`, and no NUL
# character, which no database column takes), judged on the name as the file writes it,
# which is how it is stored. A CSV record's name is judged the same way.
NAME_TOO_LONG_REASON = f"name: must be at most {NAME_MAX_LENGTH} characters"
NAME_HOLDS_NUL_REASON = "name: must not hold a NUL character"

# Which topology a row names (issue #2382), when that is none the import may write. Any
# signed-in user may read every topology's name and id (`GET /topologies`), so a reason
# that names one, or says that one exists, tells nobody anything new.
MISSING_NAME_REASON = "missing required field: name"
ID_NOT_AN_ID_REASON = (
    "id: must be a topology id as an export writes it; without one, the row is matched by its name"
)
ID_REPEATED_REASON = (
    "more than one topology in this file has this id; keep the id on the topology it belongs "
    "to and remove it from the others"
)
NAME_REPEATED_REASON = (
    "another topology in this file is also named {name!r}, and this one has no id to tell them "
    "apart; add its id, which an export writes, or give it another name"
)
LINES_WITHOUT_ID_REASON = (
    "other lines of this file are also named {name!r} and have no valid topology_id, so they may "
    "belong to this topology; give every line the topology_id of its topology, or another name"
)
NAME_AMBIGUOUS_REASON = (
    "more than one topology is named {name!r}, and this row has no id to say which one it is; "
    "add its id, which an export writes"
)
REJECTED_LINES_REASON = (
    "other lines named {name!r} were rejected and may belong to this topology; "
    "correct them, or remove them if they belong to another topology, and import again"
)
NAME_IS_ANOTHERS_REASON = (
    "the id is that of the topology named {stored!r}, not {name!r}; correct the name to update "
    "that topology, or remove the id"
)
NAME_TAKEN_REASON = (
    "no topology here has this row's id, but one is named {name!r}; remove the id to update "
    "that one by its name, or give the new topology another name"
)
NAME_DIFFERS_BY_OUTER_SPACE_REASON = (
    "no topology is named {name!r}, but one is named {stored!r}, and the names differ only by a "
    "space at the start or end; correct the name, or give a new topology another name"
)

# A JSON row that would update a topology and whose `canvas` is absent or null (issue
# #2443): it says nothing of the canvas, so it changes none. A row that creates a topology
# may leave it out, and creates an empty one.
NO_CANVAS_REASON = (
    "the row has no canvas, so it does not say what the topology holds; add the canvas, which "
    'an export writes, or write an empty one, {"nodes": [], "edges": []}, to empty the topology'
)

# A row whose handling raised something other than an HTTPException: the reason and
# the log carry the exception's class name.
ROW_FAILED_REASON_PREFIX = "row could not be imported: "

# The one turn that every rehearsal of this service waits for.
REHEARSAL_TURN = "cabling"

# The resolve-by-name call to inventory failed (TOPO-BULK-9): a fixed answer, and the
# log carries the exception's class name.
IMPORT_RESOLVE_UNAVAILABLE_DETAIL = (
    "Could not resolve device names; the import was not processed. Retry the request."
)

# The export could not read which devices the caller may see, or the names its devices have
# now (TOPO-BULK-26): fixed answers, and nothing is exported.
EXPORT_VISIBILITY_UNAVAILABLE_DETAIL = (
    "Could not verify device visibility; nothing was exported. Retry the request."
)
EXPORT_NAMES_UNAVAILABLE_DETAIL = (
    "Could not read device names from inventory; nothing was exported. Retry the request."
)


def _shown_name(name: str) -> str:
    """A name from the file in a reason that lists several: quoted when it has a blank at
    either end, which nobody could see otherwise (issue #2382: `sw-a ` is not `sw-a`). A
    reason about one topology's name always quotes it."""
    return name if name == name.strip() else repr(name)


def _topology_id(value: Any) -> uuid.UUID | None:
    """The topology id a file gives, or None when the value is not one. It comes from
    outside: it only ever selects a topology, which `_row_target` then holds to the same
    creator-or-admin rule as every other row."""
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _identity(name: Any) -> str | None:
    """What the report calls a row: its name as the file writes it, none when that is
    not text or is blank."""
    return name if isinstance(name, str) and name.strip() else None


def _file_refusals(records: list[Any], fmt: str) -> list[str | None]:
    """For each record, why the file itself leaves open which topology it names, else
    None: another record has the same id, or the record has no id and another has the
    same name. So no two rows of a file ever write one topology. In a CSV a record with an
    id is refused too when lines of its name have none: they may be its own, and it would
    be written without them. Every record counts, one that is rejected for another reason
    too."""
    fields = [rec if isinstance(rec, dict) else {} for rec in records]
    ids = [_topology_id(rec.get("id")) for rec in fields]
    names = [rec["name"] if isinstance(rec.get("name"), str) else None for rec in fields]
    id_count, name_count = Counter(ids), Counter(names)
    loose = {n for i, n in zip(ids, names, strict=True) if i is None} if fmt == "csv" else set()
    refusals: list[str | None] = []
    for topology_id, name in zip(ids, names, strict=True):
        if topology_id is not None:
            if id_count[topology_id] > 1:
                refusals.append(ID_REPEATED_REASON)
            elif name and name in loose:
                refusals.append(LINES_WITHOUT_ID_REASON.format(name=name))
            else:
                refusals.append(None)
        elif name and name_count[name] > 1:
            refusals.append(NAME_REPEATED_REASON.format(name=name))
        else:
            refusals.append(None)
    return refusals


def _record_shape_reason(rec: Any) -> str | None:
    """The fixed reject reason for a record the importer cannot read, else None.

    Checked before anything reads the record. The item must be an object, its `name`
    a string of at most `NAME_MAX_LENGTH` characters, holding no NUL character, and its
    `id` a UUID; its `canvas` must have the shape `canvas_shape.canvas_problem` checks,
    the one every canvas write is held to, reported as `canvas.<path>: <message>`. A
    null or absent `name`, `id`, or `canvas` passes; a null item does not.
    """
    if not isinstance(rec, dict):
        return ROW_NOT_AN_OBJECT_REASON
    name = rec.get("name")
    if name is not None and not isinstance(name, str):
        return NAME_NOT_A_STRING_REASON
    if name is not None:
        if "\x00" in name:
            return NAME_HOLDS_NUL_REASON
        if len(name) > NAME_MAX_LENGTH:
            return NAME_TOO_LONG_REASON
    if rec.get("id") is not None and _topology_id(rec["id"]) is None:
        return ID_NOT_AN_ID_REASON
    problem = canvas_problem(rec.get("canvas"))
    if problem is not None:
        return problem.text("canvas")
    return None


def _decode_import(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=422, detail=IMPORT_NOT_UTF8_DETAIL) from exc


# Pinned reject reason when an import row would rewire a topology currently held
# by another user's active reservation. Mirrors the reservation-scoped lock on
# PUT /topologies/{id}: bulk import must never silently rewire a topology out
# from under a live reservation it does not own.
_LOCKED_TOPOLOGY_REASON = (
    "topology is in use by an active reservation owned by another user; "
    "bulk import cannot rewire it"
)

# Pinned reject reason when an import row matches a topology created by another
# user and the actor is not an admin (issue #464). Mirrors the creator-or-admin
# gate on PUT /topologies/{id}: import is a batched caller of the same edit
# surface, not a back door around its authorization. The "not_authorized"
# prefix is the machine-readable token; the rest explains it to a human.
_NOT_OWNED_TOPOLOGY_REASON = (
    "not_authorized: topology was created by another user; "
    "only its creator or an admin can update it via import"
)

# CSV export of a topology is a flat edge list: one row per canvas edge with the
# endpoint device names. Nodes with no edges are not represented in CSV; CSV is
# a convenience view of the wiring graph, JSON is the lossless round-trip format.
TOPOLOGY_CSV_COLUMNS = [
    "topology_name",
    "source_device",
    "source_port",
    "target_device",
    "target_port",
    "layer",
    "topology_id",
]


def _empty_report(dry_run: bool) -> BulkImportReport:
    return BulkImportReport(
        dry_run=dry_run, total=0, created=0, updated=0, skipped=0, rejected=0, rows=[]
    )


def _tally(report: BulkImportReport) -> BulkImportReport:
    report.total = len(report.rows)
    report.created = sum(1 for r in report.rows if r.action == "create")
    report.updated = sum(1 for r in report.rows if r.action == "update")
    report.skipped = sum(1 for r in report.rows if r.action == "skip")
    report.rejected = sum(1 for r in report.rows if r.action == "reject")
    return report


# Export ---------------------------------------------------------------------


def _node_device(node: dict[str, Any]) -> dict[str, Any]:
    return (node.get("data") or {}).get("device") or {}


def _node_names(canvas: dict[str, Any]) -> dict[str, str]:
    """What a reject reason calls each node of an imported canvas, by node id (issue
    #2152): the device's name in the file, else the node's label, else words;
    never the node's id."""
    names: dict[str, str] = {}
    for node in canvas.get("nodes") or []:
        data = node.get("data") or {}
        element = is_element_node(node)
        name = (
            (data.get("element") or {}).get("label") if element else _node_device(node).get("name")
        )
        written = next((n for n in (name, data.get("label")) if n and n.strip()), None)
        nameless = "unnamed element" if element else "unnamed device"
        names[node.get("id")] = _shown_name(written) if written else nameless
    return names


def _validation_reasons(
    canvas: dict[str, Any], validation: TopologyValidationResponse
) -> list[str]:
    """Each refused line as `<reason>(<name> to <name>)` and each refused route as
    `<name>[<index>] (<reason>)`, named from the imported canvas (`_node_names`).

    A line is found by its id. Two lines of a file may share one, or have none, and
    then nothing says which was refused, so it is `an unnamed line`.
    """
    names = _node_names(canvas)
    lines: dict[str, str] = {}
    for edge in canvas.get("edges") or []:
        ends = [names.get(edge.get(end), "unknown device") for end in ("source", "target")]
        key = str(edge.get("id") or "")
        lines[key] = "an unnamed line" if key in lines else " to ".join(ends)
    return [
        f"{e.reason}({lines.get(e.edge_id, 'an unnamed line')})" for e in validation.invalid_edges
    ] + [
        f"{names.get(r.node_id, 'unknown device')}"
        f"[{r.index if r.index is not None else '-'}] ({r.reason})"
        for r in validation.invalid_routes
    ]


def _device_id(device: dict[str, Any]) -> uuid.UUID | None:
    """The device a node's `data.device` names by its id, or None when the id is absent or
    is not one inventory could hold."""
    try:
        return uuid.UUID(device.get("id") or "")
    except ValueError:
        return None


def _named_devices(topologies: list[Topology]) -> set[uuid.UUID]:
    """The devices of these canvases that an export names, by id. A node with no name is
    exported without one (TOPO-BULK-16), so its device is not among them."""
    devices = (
        _node_device(node) for t in topologies for node in (t.canvas_data or {}).get("nodes") or []
    )
    return {i for device in devices if device.get("name") and (i := _device_id(device))}


def _exported_name(device: dict[str, Any], names: dict[uuid.UUID, str]) -> str | None:
    """THE name an export writes for a node's device, JSON and CSV alike: the one it has
    now, from `names`, else the one the canvas stores (`current_device_names` says for
    which devices), and none for a node that stores none."""
    stored = device.get("name")
    return names.get(_device_id(device), stored) if stored else None


def canvas_ids_to_names(
    canvas: dict[str, Any] | None, names: dict[uuid.UUID, str]
) -> dict[str, Any]:
    """Return a copy of the canvas with each node device id replaced by its name.

    The device id is removed; the name travels under `node.data.device.name`
    (`_exported_name`). Edges reference React Flow node ids (not
    device ids), so they are kept verbatim.
    """
    if not canvas:
        return {"nodes": [], "edges": []}
    out = copy.deepcopy(canvas)
    for node in out.get("nodes") or []:
        device = _node_device(node)
        if "id" in device:
            name = _exported_name(device, names)
            if name:
                device["name"] = name
            device.pop("id", None)
    return out


def _readable_topologies(topologies: list[Topology]) -> tuple[list[Topology], int]:
    """The topologies whose stored canvas has the shape every reader assumes, and
    how many were left out (TOPO-BULK-24). Each one left out is logged once (its id
    and the problem, never its canvas)."""
    kept = [
        t for t in topologies if stored_canvas_readable(t.canvas_data, kind="topology", row_id=t.id)
    ]
    return kept, len(topologies) - len(kept)


def topology_to_record(topology: Topology, names: dict[uuid.UUID, str]) -> dict[str, Any]:
    # Belt and braces (defense in depth): the stored canvas_data was already
    # reduced to the allowlist when it was written, but export is the one
    # surface that reassembles a response straight from storage for an
    # external file, so it strips again rather than trust that invariant
    # silently.
    return {
        "id": str(topology.id),
        "name": topology.name,
        "canvas": strip_device_nodes(canvas_ids_to_names(topology.canvas_data, names)),
    }


def records_to_json(records: list[dict[str, Any]]) -> str:
    return json.dumps({"resource": "topologies", "version": 1, "items": records}, indent=2)


def _edge_port_name(edge_data: dict[str, Any], side: str) -> str:
    """The port name an edge's ``side`` ("source" or "target") is pinned to (issue #1006).

    Precedence: ``<side>_port_name`` (what the editor writes and the fork-save resolver
    honors, issue #531), else the legacy ``<side>Port`` that pre-#1006 CSV imports wrote,
    else empty. The React Flow ``<side>Handle`` is a handle id (``top``, ``right``), never
    a port name, so it is never read.
    """
    for key in (f"{side}_port_name", f"{side}Port"):
        value = edge_data.get(key)
        if value:
            return str(value)
    return ""


def topology_to_csv_rows(topology: Topology, names: dict[uuid.UUID, str]) -> list[dict[str, Any]]:
    """Flatten a topology's canvas edges into CSV rows keyed by device names."""
    canvas = topology.canvas_data or {}
    nodes = canvas.get("nodes") or []
    edges = canvas.get("edges") or []
    node_to_name: dict[str, str] = {}
    for node in nodes:
        node_id = node.get("id")
        name = _exported_name(_node_device(node), names)
        if node_id and name:
            node_to_name[node_id] = name
    rows: list[dict[str, Any]] = []
    for edge in edges:
        edge_data = edge.get("data") or {}
        rows.append(
            {
                # Every column here is free text: topology_name is
                # user-writable by any authenticated user (issue #910's most
                # exposed writer), a device's name is free text in inventory
                # and in the stored canvas alike, and port names come from
                # the stored canvas, so none has a server-side allowlist. layer is a canvas
                # annotation only (ADR 0009 option C), never validated
                # against a fixed enum, so it is neutralized too rather than
                # treated as a safe enumeration.
                "topology_name": csv_safe_cell(topology.name),
                "source_device": csv_safe_cell(node_to_name.get(edge.get("source"), "")),
                "source_port": csv_safe_cell(_edge_port_name(edge_data, "source")),
                "target_device": csv_safe_cell(node_to_name.get(edge.get("target"), "")),
                "target_port": csv_safe_cell(_edge_port_name(edge_data, "target")),
                "layer": csv_safe_cell(edge_data.get("layer") or ""),
                # A UUID, never free text, so it needs no quote.
                "topology_id": str(topology.id),
            }
        )
    return rows


def records_to_csv(topologies: list[Topology], names: dict[uuid.UUID, str]) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=TOPOLOGY_CSV_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for topology in topologies:
        for row in topology_to_csv_rows(topology, names):
            writer.writerow(row)
    return out.getvalue()


def read_export(topologies: list[Topology]) -> tuple[list[Topology], int, set[uuid.UUID]]:
    """The topologies the export holds, how many it leaves out because their stored
    canvas does not have the shape (``_readable_topologies``), and the devices to name.
    Run on a bulk worker thread, as ``render_export`` is and on the same terms."""
    kept, skipped = _readable_topologies(topologies)
    return kept, skipped, _named_devices(kept)


async def current_device_names(
    device_ids: set[uuid.UUID], payload: dict, authorization: str | None
) -> dict[uuid.UUID, str]:
    """The names an export writes in place of the stored ones: those the devices have now
    in inventory (issue #2442, TOPO-BULK-26).

    The export answers any signed-in user every topology, so for one who is not an admin
    only the devices they may see are asked about. A device left out of the answer, hidden
    from the caller or gone from inventory, is exported under the name its canvas stores,
    which `GET /topologies/{id}` answers the caller already. When inventory cannot say
    which devices the caller may see, or what they are called, this is a 503: a stored name
    can be another device's by now, so it is never written for a device that could not be
    checked.
    """
    if not device_ids:
        return {}
    visible = await resolve_caller_visibility(
        payload, authorization, unavailable_detail=EXPORT_VISIBILITY_UNAVAILABLE_DETAIL
    )
    asked = device_ids if visible is None else device_ids & visible
    try:
        return await fetch_device_names(sorted(asked))
    except DeviceTypesUnavailable as exc:
        logger.warning("export_device_names_unavailable reason=%s", exc)
        raise HTTPException(status_code=503, detail=EXPORT_NAMES_UNAVAILABLE_DETAIL) from None


def render_export(topologies: list[Topology], fmt: str, names: dict[uuid.UUID, str]) -> str:
    """The export body for ``fmt`` ("csv" or "json") of the topologies ``read_export``
    kept. Run on a bulk worker thread (issue #1417): it reads only each topology's
    ``id``, ``name``, and ``canvas_data``, column values the route's query already loaded,
    so it issues no query."""
    if fmt == "csv":
        return records_to_csv(topologies, names)
    return records_to_json([topology_to_record(t, names) for t in topologies])


# Import parsing -------------------------------------------------------------


def parse_json_topologies(raw: bytes) -> list[dict[str, Any]]:
    text = _decode_import(raw)
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        # The decoder's message names a position, never the file's content.
        raise HTTPException(status_code=422, detail=f"Invalid JSON: {exc}") from exc
    except (ValueError, RecursionError):
        raise HTTPException(status_code=422, detail=IMPORT_JSON_UNREADABLE_DETAIL) from None
    if holds_lone_surrogate(doc):
        raise HTTPException(status_code=422, detail=IMPORT_NOT_TEXT_DETAIL)
    if isinstance(doc, dict) and "items" in doc:
        items = doc["items"]
    elif isinstance(doc, list):
        items = doc
    else:
        raise HTTPException(
            status_code=422,
            detail="JSON import must be a list of topologies or an object with an 'items' list",
        )
    if not isinstance(items, list):
        raise HTTPException(status_code=422, detail="'items' must be a list")
    return items


def parse_csv_topologies(raw: bytes) -> list[dict[str, Any]]:
    """Group flat CSV edge rows into per-topology canvas records.

    The rows of one topology are those with the same id and the same name; without an
    id, those with the same name. Two names under one id make two records, which
    `_file_refusals` then rejects, so no two topologies' edges are ever joined.

    Each distinct source/target device name becomes a node; each row becomes an
    edge. Node ids are synthesized deterministically from the device name so an
    edge can reference its endpoints. Topology, device, and port names are read exactly
    as the cell writes them (issue #2382): HERD keeps the spaces at a name's ends, so
    a trimmed name can be another device's or another port's.
    """
    # read_csv_rows (issues #1574 and #2611) reads every line ending, lifts the field
    # limit for the read, and answers 422 for a file that is not well formed, before any
    # row is grouped, so no topology is ever stored without the lines after a broken one.
    by_topology: dict[tuple[str | None, str], dict[str, Any]] = {}
    for row in read_csv_rows(_decode_import(raw)):
        # Every cell here may carry a csv_safe_cell neutralization quote
        # added by records_to_csv (issue #910); csv_unsafe_cell strips it
        # back off before the value is used, so an exported name like "=1+1"
        # round-trips through import to the exact original rather than staying
        # quoted forever.
        topo_name = csv_unsafe_cell(row.get("topology_name")) or ""
        written_id = (row.get("topology_id") or "").strip()
        # One spelling per id; a cell that is no id is kept for its reject reason.
        topo_id = str(_topology_id(written_id) or written_id) or None
        if not topo_name and topo_id is None:
            continue
        bucket = by_topology.setdefault((topo_id, topo_name), {"nodes": {}, "edges": []})
        src = csv_unsafe_cell(row.get("source_device")) or ""
        tgt = csv_unsafe_cell(row.get("target_device")) or ""
        for dev in (src, tgt):
            if dev and dev not in bucket["nodes"]:
                node_id = f"node-{dev}"
                bucket["nodes"][dev] = {
                    "id": node_id,
                    "data": {"device": {"name": dev}, "label": dev},
                }
        if src and tgt:
            edge_data: dict[str, Any] = {
                "layer": (csv_unsafe_cell(row.get("layer")) or "").strip() or None,
            }
            # Port cells land on the keys the editor writes and the fork-save
            # resolver reads (issue #1006); an empty cell leaves the side
            # unconstrained, the same as an editor edge with no chosen port.
            for column, key in (
                ("source_port", "source_port_name"),
                ("target_port", "target_port_name"),
            ):
                port = csv_unsafe_cell(row.get(column))
                if port:
                    edge_data[key] = port
            bucket["edges"].append(
                {
                    "id": f"edge-{len(bucket['edges'])}",
                    "source": f"node-{src}",
                    "target": f"node-{tgt}",
                    "data": edge_data,
                }
            )
    records: list[dict[str, Any]] = []
    for (topo_id, topo_name), bucket in by_topology.items():
        records.append(
            {
                "id": topo_id,
                "name": topo_name,
                "canvas": {"nodes": list(bucket["nodes"].values()), "edges": bucket["edges"]},
            }
        )
    return records


def _collect_device_names(canvas: dict[str, Any] | None) -> set[str]:
    names: set[str] = set()
    for node in (canvas or {}).get("nodes") or []:
        name = _node_device(node).get("name")
        if name:
            names.add(name)
    return names


def _hidden_names_in_canvas(
    canvas: dict[str, Any] | None,
    name_to_id: dict[str, str],
    visible_ids: set[uuid.UUID],
) -> set[str]:
    """Names in ``canvas`` that resolved to a real device id outside ``visible_ids``.

    Issue #908: a non-admin caller must not learn, via the per-row reject
    reason, that a device name exists but is outside their device-group
    visibility. Every such name is returned here so the caller can fold it
    into the row's "unresolved device names" set, making a hidden name and a
    nonexistent one produce an identical per-row report.
    """
    hidden: set[str] = set()
    for name in _collect_device_names(canvas):
        local_id = name_to_id.get(name)
        if local_id is None:
            continue
        try:
            device_uuid = uuid.UUID(local_id)
        except (ValueError, TypeError):
            continue
        if device_uuid not in visible_ids:
            hidden.add(name)
    return hidden


def rewrite_canvas_names_to_ids(
    canvas: dict[str, Any], name_to_id: dict[str, str]
) -> tuple[dict[str, Any], list[str]]:
    """Replace each node device name with the resolved local id.

    Returns the rewritten canvas and the list of names that could not be
    resolved (so the caller can reject the topology with a clear reason).
    """
    out = copy.deepcopy(canvas)
    unresolved: list[str] = []
    for node in out.get("nodes") or []:
        device = _node_device(node)
        name = device.get("name")
        if not name:
            continue
        local_id = name_to_id.get(name)
        if local_id is None:
            unresolved.append(name)
            continue
        device["id"] = local_id
    return out, unresolved


def _stored_as_imported(canvas: dict[str, Any], name_to_id: dict[str, str]) -> dict[str, Any]:
    """The stored `canvas` as an import of its own export reads it, but for the ids of
    its named devices, which stay the stored ones.

    An export carries a device by name only, so an import gives a named node that has no
    id the id of its name, and leaves one that has an id and no name with neither. A
    named node keeps its stored id here: when the name now belongs to another device,
    the import points the topology at that one, which is a change.
    """
    out = copy.deepcopy(canvas)
    for node in out.get("nodes") or []:
        device = _node_device(node)
        name = device.get("name")
        if not name:
            device.pop("id", None)
        elif not device.get("id") and name in name_to_id:
            device["id"] = name_to_id[name]
    return strip_device_nodes(out)


def _csv_wiring(canvas: dict[str, Any]) -> tuple[Counter, set[Any]]:
    """What a CSV carries of `canvas`: each edge between two named devices, as often as
    it is drawn, and the named devices at the end of any other edge. Devices are told
    apart by id. Positions, the order of the edges, a device with no edge, and a network
    element are not in a CSV, so they are not here."""
    devices: dict[Any, Any] = {}
    for node in canvas.get("nodes") or []:
        device = _node_device(node)
        if node.get("id") and device.get("name"):
            devices[node["id"]] = device.get("id")
    lines: Counter = Counter()
    ends: set[Any] = set()
    for edge in canvas.get("edges") or []:
        data = edge.get("data") or {}
        pair = [devices[edge.get(e)] for e in ("source", "target") if edge.get(e) in devices]
        ends.update(pair)
        if len(pair) == 2:
            ports = (_edge_port_name(data, "source"), _edge_port_name(data, "target"))
            lines[(*pair, *ports, (data.get("layer") or "").strip())] += 1
    return lines, ends


def _row_changes_canvas(
    rewritten: dict[str, Any], stored: dict[str, Any] | None, name_to_id: dict[str, str], fmt: str
) -> bool:
    """Whether an update row says anything else than the topology's own export would.

    Judged on the save projection, as the topology PUT judges it (issue #1658), and on
    no more than the file can carry (issue #2382): a JSON row against the stored canvas
    as an import of its export reads it, a CSV row, which holds only edges, against the
    stored edges. An unchanged row writes nothing, so a CSV that changes no edge costs a
    topology none of its positions, unconnected devices, or network elements. A stored
    canvas without the shape was never exported, so any row changes it.
    """
    stored = stored or {"nodes": [], "edges": []}
    if not canvas_save_changed(rewritten, stored):
        return False
    if canvas_problem(stored) is not None:
        return True
    as_imported = _stored_as_imported(stored, name_to_id)
    if fmt == "json":
        return canvas_save_changed(rewritten, as_imported)
    lines, ends = _csv_wiring(rewritten)
    # Every node of a CSV row's canvas is the end of one of its lines, also of a line
    # that names one device only and so makes no edge.
    ends |= {_node_device(node).get("id") for node in rewritten["nodes"]}
    return (lines, ends) != _csv_wiring(as_imported)


# Import ----------------------------------------------------------------------


def _read_import(raw: bytes, fmt: str) -> tuple[list[Any], list[str | None], set[str]]:
    """The import's CPU work, run on a bulk worker thread (issue #1417): the file
    parsed into records, each record's reject reason (its shape's,
    `_record_shape_reason`, else the file's, `_file_refusals`; None for a record that
    has neither), and every device name the records carry. The row loop rejects a record
    by the reason computed here and judges both nowhere else; a record with a reason
    adds no name."""
    if fmt == "json":
        records = parse_json_topologies(raw)
    elif fmt == "csv":
        records = parse_csv_topologies(raw)
    else:
        raise HTTPException(status_code=422, detail="format must be 'csv' or 'json'")
    reasons = [
        _record_shape_reason(rec) or refusal
        for rec, refusal in zip(records, _file_refusals(records, fmt), strict=True)
    ]
    all_names: set[str] = set()
    for rec, reason in zip(records, reasons, strict=True):
        if reason is None:
            all_names |= _collect_device_names(rec.get("canvas"))
    return records, reasons, all_names


async def import_topologies(
    db: AsyncSession,
    raw: bytes,
    fmt: str,
    dry_run: bool,
    actor_id: uuid.UUID,
    actor_name: str,
    actor_role: str = "user",
    authorization: str | None = None,
) -> BulkImportReport:
    records, reasons, all_names = await run_bulk_work(_read_import, raw, fmt)

    # Issue #908: resolve the caller's device visibility ONCE per request,
    # before any name is resolved or any row is judged, mirroring the #763
    # pattern on POST /topologies/{id}/validate. None for an admin (no
    # filter, no inventory call); a non-admin's own visible-device set
    # otherwise. An unanswerable lookup fails CLOSED with a 503, never an
    # unfiltered pass.
    visible_ids = await resolve_caller_visibility(
        {"sub": str(actor_id), "role": actor_role},
        authorization,
        unavailable_detail=(
            "Could not verify device visibility; the import was not processed. Retry the request."
        ),
    )

    # Resolve every device name across the whole batch (collected by `_read_import`)
    # in one inventory call, then rewrite per topology. Keeps import O(1) HTTP calls
    # regardless of row count. This lookup stays unfiltered by design (issue #908):
    # it answers whether a name exists anywhere, exactly the internal resolve-by-name
    # contract already had; the visibility filter above is applied per row, below,
    # so a hidden device produces the same outcome as a nonexistent one.
    try:
        name_to_id = await resolve_device_names(sorted(all_names)) if all_names else {}
    except UpstreamBodyUnusable as exc:
        # A resolved id is the one value name resolution writes into a canvas
        # (`data.device.id`), so `resolve_device_names` takes only a UUID string.
        logger.warning("import_device_name_resolve_unusable reason=%s", exc.reason)
        raise HTTPException(status_code=503, detail=IMPORT_RESOLVE_UNAVAILABLE_DETAIL) from None
    except Exception as exc:
        logger.warning("import_device_name_resolve_failed error=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail=IMPORT_RESOLVE_UNAVAILABLE_DETAIL) from None

    is_admin = actor_role in ("admin", "superadmin")
    rows_args = (records, reasons, name_to_id, visible_ids, actor_id, actor_name, is_admin, fmt)
    if dry_run:
        # Issue #1064: the dry run is a rehearsal of the commit, not a
        # separate code path, so its report equals the committing report row
        # for row on the same starting data.
        async with AsyncExitStack() as stack:

            async def restart_rehearsal() -> AsyncSession:
                await stack.aclose()
                return await stack.enter_async_context(rehearsal_session(db, REHEARSAL_TURN))

            report = await _import_topology_groups(
                await restart_rehearsal(), *rows_args, restart_rehearsal=restart_rehearsal
            )
    else:
        report = await _import_topology_groups(db, *rows_args)
    report.dry_run = dry_run
    return report


async def _row_target(
    db: AsyncSession,
    topology_id: uuid.UUID | None,
    name: str,
    fmt: str,
    actor_id: uuid.UUID,
    is_admin: bool,
    created: set[str],
) -> tuple[Topology | None, str | None]:
    """The topology the row updates, or why it is rejected; neither when the row creates
    one (issue #2382, TOPO-BULK-14, TOPO-BULK-15, TOPO-BULK-25).

    By its id: the topology that has it, when the actor may update it and the row gives
    it its own name. An id no topology has (a file from another HERD, or a topology
    deleted since) says the row came from none of these, so the row never updates one
    that has its name; it creates one, unless the name is taken. `created` holds the names
    earlier rows of this file created a topology under. No other topology had such a name
    then, or the row had been rejected, so a row whose id tells it apart from those does
    not look the name up again.

    By its name when the row has no id: the one topology of exactly that name that the
    actor may update. A CSV row with no id is held to one topology of the name at all,
    since the lines of two that share it have become one row. Two topologies of the name,
    the actor's own first, are enough to tell all of this, so no more are read: HERD may
    hold thousands of one name.

    An id that is not the actor's to update is rejected, never treated as unknown: the
    export holds every user's topologies, and an unchanged one must create nothing. That
    tells them no more than `GET /topologies/{id}` does.
    """

    def may_update(topology: Topology) -> bool:
        return is_admin or str(topology.created_by) == str(actor_id)

    if topology_id is not None:
        found = (
            await db.execute(select(Topology).where(Topology.id == topology_id))
        ).scalar_one_or_none()
        if found is not None:
            if not may_update(found):
                return None, _NOT_OWNED_TOPOLOGY_REASON
            if found.name != name:
                return None, NAME_IS_ANOTHERS_REASON.format(stored=found.name, name=name)
            return found, None

    def stored_before(wanted: str) -> bool:
        return topology_id is None or wanted not in created

    exact: list[Topology] = []
    if stored_before(name):
        own_first = (Topology.created_by == actor_id).desc()
        query = select(Topology).where(Topology.name == name).order_by(own_first).limit(2)
        exact = list((await db.execute(query)).scalars().all())
    updatable = [t for t in exact if may_update(t)]
    if updatable:
        if topology_id is not None:
            return None, NAME_TAKEN_REASON.format(name=name)
        if len(updatable) > 1 or (fmt == "csv" and len(exact) > 1):
            return None, NAME_AMBIGUOUS_REASON.format(name=name)
        return updatable[0], None
    if exact:
        return None, _NOT_OWNED_TOPOLOGY_REASON
    trimmed = name.strip()
    if not trimmed:
        return None, MISSING_NAME_REASON
    if trimmed == name or not stored_before(trimmed):
        return None, None
    query = select(Topology.id).where(Topology.name == trimmed).limit(1)
    if (await db.execute(query)).first() is not None:
        return None, NAME_DIFFERS_BY_OUTER_SPACE_REASON.format(name=name, stored=trimmed)
    return None, None


async def _import_topology_groups(
    db: AsyncSession,
    records: list[dict[str, Any]],
    reasons: list[str | None],
    name_to_id: dict[str, str],
    visible_ids: set[uuid.UUID] | None,
    actor_id: uuid.UUID,
    actor_name: str,
    is_admin: bool,
    fmt: str,
    *,
    restart_rehearsal: Callable[[], Awaitable[AsyncSession]] | None = None,
) -> BulkImportReport:
    """Run every topology row through the real create and update path on `db`
    (the request session, or a rehearsal session for a dry run). `reasons` holds
    what each record is rejected for, computed with the parse (`_read_import`)."""
    report = _empty_report(False)
    created: set[str] = set()

    row_args = (
        records,
        reasons,
        name_to_id,
        visible_ids,
        actor_id,
        actor_name,
        is_admin,
        fmt,
        created,
    )
    if fmt != "csv":
        report.rows, _ = await _import_topology_rows(db, range(len(records)), *row_args)
        return _tally(report)

    # An otherwise valid id on one line can split a CSV topology into two records.
    # Judge records of the exact same name together, keeping their ids distinct.
    groups: dict[str, list[int]] = {}
    for index, record in enumerate(records):
        groups.setdefault(record["name"], []).append(index)
    for name, indices in groups.items():
        # A rehearsal is bound to one connection. After a disconnect its outer
        # transaction is gone, so run the remaining groups in a fresh rehearsal.
        if restart_rehearsal and isinstance(db.bind, AsyncConnection) and db.bind.invalidated:
            db = await restart_rehearsal()
        if len(indices) == 1:
            rows, _ = await _import_topology_rows(db, indices, *row_args)
            report.rows.extend(rows)
            continue

        # The group holds each topology it changed until its commit, so every import takes
        # them in the order of their ids (the parser writes an id in one spelling): two
        # that took them in the order of their files could each hold what the other needs.
        indices = sorted(indices, key=lambda index: str(records[index]["id"]))

        # Keep each row's commit and rollback local to a savepoint, including
        # version retries. The enclosing savepoint also works inside a dry run.
        rows = []
        try:
            connection = await savepoint_connection(db)
            async with connection.begin_nested() as group:
                async with AsyncSession(
                    bind=connection,
                    join_transaction_mode="create_savepoint",
                    expire_on_commit=False,
                ) as session:
                    rows, written = await _import_topology_rows(session, indices, *row_args)
                rejected = any(row.action == "reject" for row in rows)
                if rejected:
                    await group.rollback()
                    created.discard(name)
            await db.commit()
        except HTTPException:
            # The row loop propagates a 503 to stop the entire request.
            raise
        except Exception as exc:
            # A lost connection can invalidate the outer transaction even when
            # the row loop handled the original failure.
            await db.rollback()
            created.discard(name)
            report.rows.extend(_failed_csv_group(name, indices, rows, reasons, type(exc).__name__))
            continue

        # Only replace actual writes after a successful group rollback. Keep
        # the original refusals and any updates that wrote nothing.
        if rejected:
            for row in rows:
                if row.row in written:
                    row.action = "reject"
                    row.reason = REJECTED_LINES_REASON.format(name=name)
        report.rows.extend(rows)
    report.rows.sort(key=lambda row: row.row)
    return _tally(report)


def _failed_csv_group(
    name: str, indices: list[int], rows: list[RowResult], reasons: list[str | None], error: str
) -> list[RowResult]:
    """Keep a row's own refusal, even if the group failed before the row loop ran."""
    refusals = {row.row: row.reason for row in rows if row.action == "reject"}
    failed = []
    for index in indices:
        reason = refusals.get(index) or reasons[index]
        if reason is None:
            logger.warning("import_row_failed row=%s error=%s", index, error)
            reason = ROW_FAILED_REASON_PREFIX + error
        failed.append(
            RowResult(row=index, action="reject", identity=_identity(name), reason=reason)
        )
    return failed


async def _create_imported_topology(
    db: AsyncSession, name: str, canvas: dict[str, Any], actor_id: uuid.UUID, actor_name: str
) -> None:
    """Write the new topology and its first version in the same transaction."""
    topology = Topology(
        name=name,
        created_by=actor_id,
        owner_name=actor_name,
        canvas_data=canvas,
    )
    db.add(topology)
    await db.flush()
    snapshot = TopologyVersion(
        topology_id=topology.id,
        version_number=1,
        canvas_data=canvas,
        name=name,
        description="Imported via bulk import",
        created_by=actor_id,
        author_name=actor_name,
    )
    db.add(snapshot)
    await db.commit()


async def _import_topology_rows(
    db: AsyncSession,
    indices: Iterable[int],
    records: list[dict[str, Any]],
    reasons: list[str | None],
    name_to_id: dict[str, str],
    visible_ids: set[uuid.UUID] | None,
    actor_id: uuid.UUID,
    actor_name: str,
    is_admin: bool,
    fmt: str,
    created: set[str],
) -> tuple[list[RowResult], set[int]]:
    """Return the row outcomes and which of them actually wrote a topology."""
    # Local import of the validator to avoid a circular import at module load
    # (routes/topologies imports nothing from here, but keep the dependency one-way).
    from app.services.topology_validation import run_full_topology_validation

    rows: list[RowResult] = []
    written: set[int] = set()
    for index in indices:
        rec, file_reason = records[index], reasons[index]
        name = (rec.get("name") if isinstance(rec, dict) else None) or ""
        identity = _identity(name)
        if file_reason is None and not name:
            file_reason = MISSING_NAME_REASON
        if file_reason is not None:
            rows.append(
                RowResult(row=index, action="reject", identity=identity, reason=file_reason)
            )
            continue
        try:
            canvas = rec.get("canvas") or {"nodes": [], "edges": []}
            rewritten, unresolved = rewrite_canvas_names_to_ids(canvas, name_to_id)
            if visible_ids is not None:
                # Issue #908: a name that DID resolve, but to a device outside
                # this non-admin caller's visibility, is folded into the same
                # unresolved set, so the reject reason below is byte-identical
                # to a genuinely nonexistent name.
                unresolved = sorted(
                    set(unresolved) | _hidden_names_in_canvas(canvas, name_to_id, visible_ids)
                )
            # An imported file is caller-supplied input like any other: reduce
            # every device node's `data.device` to the allowlist before it is
            # validated or written.
            rewritten = strip_device_nodes(rewritten)
            if unresolved:
                rows.append(
                    RowResult(
                        row=index,
                        action="reject",
                        identity=identity,
                        reason="unresolved device names: "
                        + ", ".join(map(_shown_name, sorted(set(unresolved)))),
                    )
                )
                continue

            if visible_ids is not None:
                # Issue #908, second layer (defense in depth): a device node
                # can carry a raw `data.device.id` with no `name` at all,
                # bypassing name resolution (and the fold above) entirely.
                # Redact any such node exactly as the user-facing validate
                # route does (issue #763), so it reports the existing
                # `missing_device` reason and never reaches the L3 pass.
                rewritten = redact_invisible_device_nodes(rewritten, visible_ids)

            # Run the existing full validator (edges + L3) against the rewritten
            # canvas before any write; it is read-only, reading connections (and,
            # for a canvas carrying data.l3, inventory) but never touching this row.
            validation = await run_full_topology_validation(rewritten, db)
            if not validation.valid:
                # Named from the canvas as the file holds it: the rewritten one has
                # lost the names of the nodes the visibility check redacted.
                refused = _validation_reasons(canvas, validation)
                rows.append(
                    RowResult(
                        row=index,
                        action="reject",
                        identity=identity,
                        reason=f"topology validation failed: {', '.join(refused)}",
                    )
                )
                continue

            # Which topology the row updates, if any (issue #2382). It runs before the
            # changed-canvas check because the interactive PUT refuses a non-owner
            # regardless of body.
            existing, refusal = await _row_target(
                db, _topology_id(rec.get("id")), name, fmt, actor_id, is_admin, created
            )
            if existing is not None and rec.get("canvas") is None:
                refusal = NO_CANVAS_REASON
            if refusal is not None:
                rows.append(
                    RowResult(row=index, action="reject", identity=identity, reason=refusal)
                )
                continue

            if existing is None:
                await _create_imported_topology(db, name, rewritten, actor_id, actor_name)
                created.add(name)
                written.add(index)
                rows.append(RowResult(row=index, action="create", identity=identity))
                continue

            # Update path. Only a row that differs from the topology's own export
            # rewires the topology, so an unchanged re-import is a no-op update (no new
            # version row, no lock check needed), and the reservation-lock guard only
            # runs when the wiring would change. Unlike the PUT, an import that differs
            # only in the fields the editor derives on load (a device's name and status,
            # a line's path status, view state) writes nothing: a file's display fields
            # are as old as its export, and storing them would put back older names and
            # statuses with no version to restore from and no lock check.
            canvas_changed = _row_changes_canvas(rewritten, existing.canvas_data, name_to_id, fmt)
            if canvas_changed and not is_admin:
                # Reservation-scoped lock, mirroring PUT /topologies/{id}: a
                # topology held by another user's active reservation must not be
                # rewired. The guard fails open if reservations is unreachable.
                blocking = await find_blocking_reservations(existing.id)
                others = [b for b in blocking if str(b.get("user_id") or "") != str(actor_id)]
                if others:
                    rows.append(
                        RowResult(
                            row=index,
                            action="reject",
                            identity=identity,
                            reason=_LOCKED_TOPOLOGY_REASON,
                        )
                    )
                    continue

            if canvas_changed:
                existing.canvas_data = rewritten
                existing.modified_by = actor_id
                snapshot = TopologyVersion(
                    topology_id=existing.id,
                    canvas_data=rewritten,
                    name=name,
                    description="Updated via bulk import",
                    created_by=actor_id,
                    author_name=actor_name,
                )
                # version_number is allocated as max+1 under the unique
                # constraint; commit_with_new_version serializes concurrent
                # writers rather than risking a raw IntegrityError 500.
                await commit_with_new_version(db, existing, snapshot)
                written.add(index)
            rows.append(RowResult(row=index, action="update", identity=identity))
        except HTTPException as exc:
            await db.rollback()
            # S9 review fix, round 2: a 503 (l3_config_unavailable: inventory
            # could not be asked to judge this row's routing intent at all)
            # STOPS the import request from processing any further row, the
            # same way the upfront resolve_device_names failure does, rather
            # than being swallowed as a per-row reject: unlike a genuine
            # validation failure, this row was never actually judged, so
            # "reject this one row" would be misleading and the rest of the
            # batch is equally unjudged. Earlier commits stand. A CSV group
            # still being judged and a dry run both discard their savepoints.
            if exc.status_code == 503:
                raise
            rows.append(
                RowResult(row=index, action="reject", identity=identity, reason=str(exc.detail))
            )
        except Exception as exc:
            await db.rollback()
            logger.warning("import_row_failed row=%s error=%s", index, type(exc).__name__)
            rows.append(
                RowResult(
                    row=index,
                    action="reject",
                    identity=identity,
                    reason=ROW_FAILED_REASON_PREFIX + type(exc).__name__,
                )
            )

    return rows, written
