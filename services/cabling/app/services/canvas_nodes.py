"""Canvas node/element resolution: the leaf module behind every canvas reader.

Moved out of ``fork_save_service.py`` (R1 review fix on 2ade362c, ADR 0014 phase 1,
issue #34) so it has zero dependency on anything else in ``app.services`` or
``app.routes``. Every other canvas-reading module (``l3_intent.py``,
``topology_validation.py``, ``fork_save_service.py``, ``fork_service.py``) imports
from here instead of from each other, which is what let the fork write paths drop
their function-local "avoid a cycle" imports: there is no cycle left to avoid.

``fork_save_service`` re-exports ``node_to_device_map``, ``node_to_element_map``, and
``classify_element_edge`` for existing importers of that module.

``strip_device_nodes`` (with its ``DEVICE_NODE_ALLOWED_KEYS`` allowlist) is the one
place every cabling write boundary reduces a device node's ``data.device`` to what the
codebase actually reads off it, so a device's ``field_data`` (which can carry
clear-text credentials) never enters a stored canvas.

``canvas_save_projection`` is the one reading of whether a save changed a canvas
(issue #1658): a topology PUT and an import update ask ``canvas_save_changed``, which
compares projections, so a save that differs from the stored canvas only in the fields
the editor derives on load is not a change.
"""

import uuid

# The only keys of a device node's `data.device` that cabling may persist and
# return, derived from every read site across the frontend and backend (a
# hardening pass, not a new feature): an inventory device record is fetched
# fresh by id wherever real detail is needed (there are no cross-schema
# FK/JOINs in HERD), so a canvas node only ever needs enough of the device to
# render itself and to let the few callers below key off it.
#
# - "id": the one key the backend itself reads off a device node
#   (node_to_device_map above, fork_save_service's removed-id check, and
#   routes/templates.py's instantiate flow, which writes it onto a role
#   placeholder).
# - "name": frontend/src/lib/canvasNodes.ts canvasNodeLabel,
#   components/topology-editor/RoutingPanel.tsx, nodes/DeviceNode.tsx.
# - "topology_type": nodes/DeviceNode.tsx's color class, and
#   pages/TopologyEditorPage.tsx's cross-type (PHYSICAL/CLOUD) edge guard.
# - "connection_type": lib/l3.ts's isLayer3Switch, which gates whether the
#   Routing panel and the route-count badge apply to this node at all.
# - "status": nodes/DeviceNode.tsx's non-AVAILABLE badge.
# - "template_name": nodes/DeviceNode.tsx's caption, and
#   routes/templates.py's _extract_role_template, which reads it to name a
#   template role.
# - "template_icon": nodes/DeviceNode.tsx's icon image.
# - "role": never a real inventory device field; the placeholder key
#   routes/templates.py writes in place of a device (_extract_role_template)
#   and reads back at instantiation (_instantiate_canvas) for a
#   topology-template's canvas, which reuses this same device-node shape.
#
# Deliberately excluded for lack of any read site: template_id,
# template_vendor, template_model, template_part_number, driver_id,
# driver_name, driver_sha256, driver_filename, exclusive, created_at,
# created_by, created_by_name, modified_by, modified_by_name,
# poll_interval_seconds, resolved_poll_interval_seconds, and, above all,
# field_data (which can carry clear-text device credentials) and anything
# else credential-shaped. A device node never carries a "ports" key either
# (Device has none; ports are fetched separately by device id), so there is
# nothing to allow there.
DEVICE_NODE_ALLOWED_KEYS = frozenset(
    {
        "id",
        "name",
        "topology_type",
        "connection_type",
        "status",
        "template_name",
        "template_icon",
        "role",
    }
)


def strip_device_nodes(canvas: dict) -> dict:
    """Return a copy of ``canvas`` with every device node's ``data.device``
    reduced to ``DEVICE_NODE_ALLOWED_KEYS``.

    Applied at every cabling write boundary (topology create/update/clone,
    bulk import, template create/update/instantiate, and every fork write) so
    a device node's ``field_data`` and any other non-allowlisted key never
    reaches a stored canvas, regardless of what a caller (editor, import
    file, or a raw API request) sent.

    Never mutates ``canvas``. A node is treated as a device node purely by
    the shape of its own data (an object under ``data.device``), the same
    test the rest of this module uses, not by its ``type`` tag: this also
    catches a legacy thin node saved before the seed fix that set the
    ``deviceNode`` type discriminator. Every other node (network elements,
    dynamic placeholders), every edge, and every other top-level canvas key
    (e.g. ``viewport``) pass through untouched, by reference. A node that is
    not a dict, or whose ``data``/``data.device`` is not a dict, is returned
    unchanged: narrowing a device dict is this function's only job, not
    validating canvas shape. Returns ``canvas`` itself, unchanged, when
    nothing needed stripping (idempotent: a second pass over already-stripped
    data is always a no-op).
    """
    if not isinstance(canvas, dict):
        return canvas
    nodes = canvas.get("nodes")
    if not isinstance(nodes, list):
        return canvas

    new_nodes = []
    changed = False
    for node in nodes:
        if not isinstance(node, dict):
            new_nodes.append(node)
            continue
        data = node.get("data")
        device = data.get("device") if isinstance(data, dict) else None
        if not isinstance(device, dict):
            new_nodes.append(node)
            continue
        stripped_device = {k: v for k, v in device.items() if k in DEVICE_NODE_ALLOWED_KEYS}
        if stripped_device.keys() == device.keys():
            new_nodes.append(node)
            continue
        changed = True
        new_nodes.append({**node, "data": {**data, "device": stripped_device}})

    if not changed:
        return canvas
    return {**canvas, "nodes": new_nodes}


ELEMENT_NODE_TYPE = "networkElementNode"


def is_element_node(node: object) -> bool:
    """True for a network element node (ADR 0012): ``type == "networkElementNode"``.

    The same test ``node_to_element_map`` uses, so every reader classifies an element
    identically.
    """
    return isinstance(node, dict) and node.get("type") == ELEMENT_NODE_TYPE


def is_device_node(node: object) -> bool:
    """True for a device node: an object under ``data.device``, and not an element.

    Shape-based like ``strip_device_nodes`` (a legacy node may carry no ``type``). An
    element node is never a device node even when it carries a stray ``data.device``
    (issue #1005: older template saves wrote a role onto element nodes).
    """
    if not isinstance(node, dict) or is_element_node(node):
        return False
    data = node.get("data")
    return isinstance(data, dict) and isinstance(data.get("device"), dict)


# What the editor writes into a canvas from somewhere other than a user edit
# (issue #1658): `canvas_save_projection` drops these when a topology PUT or an
# import update judges whether the canvas changed. Each set mirrors a place in
# the frontend, and tests/unit/test_canvas_save_projection_parity.py reads that
# source and holds the two equal, so a key the editor starts writing on load fails
# a test until it is added here.
#
# - HYDRATED_DEVICE_KEPT_KEYS: on a node the load hydrates, `hydrateCanvasNodes`
#   REPLACES `data.device` with the inventory record it fetched by `id`, so every
#   other key of the stored `data.device` is the load's, including keys the load
#   removes (the template placeholder `role` an instantiated topology stores,
#   which the inventory record and `PERSISTABLE_DEVICE_KEYS` never carry). Only
#   the id, which names the device and is all the wiring reads, is compared.
# - LOAD_DERIVED_DEVICE_NODE_KEYS: what `hydrateCanvasNodes` writes on the node
#   itself beside `data`: its `type`, which the load sets to "deviceNode" over
#   whatever was stored (a network element is never hydrated).
# - LOAD_DERIVED_DEVICE_NODE_DATA_KEYS: the keys `hydrateCanvasNodes` writes
#   beside `device` on the node's `data`.
# - PATH_CHECK_EDGE_DATA_KEYS: what `updateEdgePathStatuses`
#   (frontend/src/stores/topologyStore.ts) writes on a line's `data` from the
#   path check.
# - NODE_VIEW_KEYS, EDGE_VIEW_KEYS: React Flow's view state, which the editor
#   no longer sends (`NODE_VIEW_FIELDS`, `EDGE_VIEW_FIELDS` in
#   frontend/src/lib/canvasPersist.ts) but a row saved before issue #1655 holds.
# - EDITOR_VIEW_CANVAS_KEYS: the top-level `selectedEdgeLayer` (the editor's
#   layer tool, which every editor Save sends) and `viewport` (which no editor
#   Save sends, but an API create or import may store).
HYDRATED_DEVICE_KEPT_KEYS = frozenset({"id"})
LOAD_DERIVED_DEVICE_NODE_KEYS = frozenset({"type"})
LOAD_DERIVED_DEVICE_NODE_DATA_KEYS = frozenset({"label", "topologyType"})
PATH_CHECK_EDGE_DATA_KEYS = frozenset({"pathValid", "pathHopCount"})
NODE_VIEW_KEYS = frozenset({"selected", "dragging", "resizing", "measured", "width", "height"})
EDGE_VIEW_KEYS = frozenset({"selected", "animated", "style", "zIndex"})
EDITOR_VIEW_CANVAS_KEYS = frozenset({"selectedEdgeLayer", "viewport"})


def _is_hydrated_by_load(node: dict) -> bool:
    """True for a node the editor's load rewrites from inventory: a device node
    (``is_device_node``, so never a network element) whose ``data.device.id`` is a
    non-empty string, the same nodes ``hydrateCanvasNodes`` types and refreshes."""
    if not is_device_node(node):
        return False
    device_id = node["data"]["device"].get("id")
    return isinstance(device_id, str) and device_id != ""


def _project_node(node: object) -> object:
    if not isinstance(node, dict):
        return node
    if not _is_hydrated_by_load(node):
        return {k: v for k, v in node.items() if k not in NODE_VIEW_KEYS}
    projected = {
        k: v
        for k, v in node.items()
        if k not in NODE_VIEW_KEYS and k not in LOAD_DERIVED_DEVICE_NODE_KEYS
    }
    data = node["data"]
    projected_data = {k: v for k, v in data.items() if k not in LOAD_DERIVED_DEVICE_NODE_DATA_KEYS}
    projected_data["device"] = {
        k: v for k, v in data["device"].items() if k in HYDRATED_DEVICE_KEPT_KEYS
    }
    projected["data"] = projected_data
    return projected


def _project_edge(edge: object) -> object:
    if not isinstance(edge, dict):
        return edge
    projected = {k: v for k, v in edge.items() if k not in EDGE_VIEW_KEYS}
    data = edge.get("data")
    if isinstance(data, dict):
        projected["data"] = {k: v for k, v in data.items() if k not in PATH_CHECK_EDGE_DATA_KEYS}
    return projected


def canvas_save_projection(canvas: object) -> object:
    """The part of a canvas a save is judged on: ``canvas`` without what the
    editor writes from inventory, the path check, or React Flow (issue #1658).

    The ONE reading of "did this save change the canvas" (through
    ``canvas_save_changed``), used only where a topology PUT (``update_topology``)
    and an import update (``import_topologies``) decide whether to append a version
    and consult the edit lock: two canvases whose projections are equal differ only
    in the fields the editor's load, its path check, React Flow, or its layer tool
    write, never in a node, a line, their order, a position, a device id, a port,
    or a route. It is never stored, never returned, and never applied to a version
    diff. A limit by decision: the PUT stores the display fields as sent, and the JSON
    and CSV exports write a device's stored name when the caller may not see the device,
    when it was deleted, or when its stored id is not a UUID (TOPO-BULK-26), so a save
    that differs only in them can change the names such an export shows with no version;
    the wiring reads device ids, which are always compared.

    Dropped: the top-level ``EDITOR_VIEW_CANVAS_KEYS``; ``NODE_VIEW_KEYS`` on every
    node and ``EDGE_VIEW_KEYS`` on every edge; ``PATH_CHECK_EDGE_DATA_KEYS`` from an
    edge's ``data``; and, on a node the load hydrates (a device node whose
    ``data.device.id`` is a non-empty string), every key of ``data.device`` but
    ``HYDRATED_DEVICE_KEPT_KEYS``, ``LOAD_DERIVED_DEVICE_NODE_DATA_KEYS`` from
    ``data``, and ``LOAD_DERIVED_DEVICE_NODE_KEYS`` (its ``type``, whatever it is)
    from the node. Everything else is kept, in particular node ids and positions,
    the order of nodes and of edges, ``data.device.id``, ``data.l3``,
    ``isProposal``, a network element's ``type`` and ``data.element``, and an
    edge's endpoints, handles, layer, ports, and ``portsCabled``. A node the load
    does not hydrate keeps every key but the view keys, and a node or edge that is
    not an object, a non-object ``data``, and a canvas that is not an object pass
    through as they are, so a stored canvas of any shape can be compared. Never
    mutates ``canvas``; idempotent.
    """
    if not isinstance(canvas, dict):
        return canvas
    projected = {k: v for k, v in canvas.items() if k not in EDITOR_VIEW_CANVAS_KEYS}
    nodes = canvas.get("nodes")
    if isinstance(nodes, list):
        projected["nodes"] = [_project_node(node) for node in nodes]
    edges = canvas.get("edges")
    if isinstance(edges, list):
        projected["edges"] = [_project_edge(edge) for edge in edges]
    return projected


def canvas_save_changed(sent: object, stored: object) -> bool:
    """Whether a save of ``sent`` over ``stored`` changes the canvas (TOPO-STRIP-4):
    their save projections differ. An equal pair answers False without projecting,
    so the common no-op Save costs one comparison (the projection runs on the event
    loop)."""
    if sent == stored:
        return False
    return canvas_save_projection(sent) != canvas_save_projection(stored)


def node_to_device_map(canvas: dict) -> dict[str, uuid.UUID]:
    """Map React Flow node ids to device UUIDs, mirroring the topology validator."""
    nodes = canvas.get("nodes") or []
    mapping: dict[str, uuid.UUID] = {}
    for node in nodes:
        node_id = node.get("id")
        device_id_str = ((node.get("data") or {}).get("device") or {}).get("id")
        if not node_id or not device_id_str:
            continue
        try:
            mapping[node_id] = uuid.UUID(device_id_str)
        except (ValueError, TypeError):
            continue
    return mapping


def node_to_element_map(canvas: dict) -> dict[str, str]:
    """Map React Flow node ids to network element ids (ADR 0012 phase 1, issue #22).

    Populated from nodes whose ``type`` is ``"networkElementNode"``, keyed by node id,
    valued by ``data.element.id`` (the client-minted element UUID). A node of that type
    with no ``data.element.id`` falls back to the node id itself, so a malformed element
    node still classifies as an element rather than silently vanishing from the map.
    Shared by the topology validator and ``resolve_canvas_wiring`` so both classify an
    element edge identically.
    """
    nodes = canvas.get("nodes") or []
    mapping: dict[str, str] = {}
    for node in nodes:
        if not is_element_node(node):
            continue
        node_id = node.get("id")
        if not node_id:
            continue
        element_id = ((node.get("data") or {}).get("element") or {}).get("id")
        mapping[node_id] = element_id or node_id
    return mapping


def classify_element_edge(
    edge: dict,
    node_to_device: dict[str, uuid.UUID],
    node_to_element: dict[str, str],
) -> str | None:
    """Classify one canvas edge against the element/device maps (ADR 0012 phase 1).

    The single shared classifier behind both the topology validator and
    ``resolve_canvas_wiring``, so the validator and the fork-save resolver agree on
    which edges are element attachments and which of those are valid. Direction is
    accepted either way: the frontend normalizes device-as-source, but an older client
    or a hand-edited import may hand back the element first.

    Returns one of:

    - ``"attachment"``: exactly one endpoint is a network element, the other is a
      known device, and the device-side port name (``target_port_name`` when the
      device is the target, ``source_port_name`` when the device is the source) is
      non-empty. This is the only shape the topology validator accepts and the only
      shape ``resolve_canvas_wiring`` should count.
    - ``"element_to_element"``: both endpoints are network elements.
    - ``"element_edge_no_port"``: exactly one endpoint is a network element, the other
      is a known device, but the device-side port name is missing or empty.
    - ``None``: not an element edge (neither endpoint is in ``node_to_element``), OR
      exactly one endpoint is an element and the other resolves to no known device
      either. That second case is deliberately left for the caller's own
      missing-device/unresolvable-endpoint handling, since a dangling node reference
      is a dangling node reference regardless of what the other end is.
    """
    source_node = edge.get("source")
    target_node = edge.get("target")
    source_is_element = source_node in node_to_element
    target_is_element = target_node in node_to_element

    if not source_is_element and not target_is_element:
        return None

    if source_is_element and target_is_element:
        return "element_to_element"

    source_device = node_to_device.get(source_node) if source_node else None
    target_device = node_to_device.get(target_node) if target_node else None
    device_side_id = target_device if source_is_element else source_device
    if device_side_id is None:
        return None

    edge_data = edge.get("data") or {}
    device_side_port = (
        edge_data.get("target_port_name")
        if source_is_element
        else edge_data.get("source_port_name")
    )
    if not device_side_port:
        return "element_edge_no_port"

    return "attachment"


def edge_port_constraints(edge: dict) -> tuple[str | None, str | None]:
    """The (source_port, target_port) an edge is pinned to (issue #531).

    The one reading of ``data.source_port_name``/``data.target_port_name`` shared by
    ``resolve_canvas_wiring`` (the fork save) and ``validate_canvas_edges`` (its
    pre-check), so both judge a constrained edge by the same rule (issue #1007). A
    blank string is treated as absent, same as a missing key.
    """
    edge_data = edge.get("data") or {}
    raw_source_port = edge_data.get("source_port_name")
    raw_target_port = edge_data.get("target_port_name")
    source_port = str(raw_source_port) if raw_source_port else None
    target_port = str(raw_target_port) if raw_target_port else None
    return source_port, target_port


def redact_invisible_device_nodes(
    canvas: dict | None,
    visible_device_ids: set[uuid.UUID],
) -> dict | None:
    """Drop every device node whose device is outside ``visible_device_ids``.

    Issue #763: the user-facing topology validate route answers, per device id
    in the caller's own canvas, whether the device is reachable and (since ADR
    0014 phase 1) what its interfaces and subnets are. Non-admin device
    visibility is device-group gated everywhere else, so for a non-admin caller
    the canvas is redacted here BEFORE validation runs, rather than teaching
    each pass its own visibility rule.

    A redacted node is removed outright, so every downstream reader
    (``node_to_device_map``, ``walk_l3_nodes``, ``resolve_canvas_wiring``, the
    edge BFS, the response's ``device_ids``) treats it exactly as it treats a
    node that is not on the canvas at all: an edge touching it is reported with
    the existing ``missing_device`` reason, which is what an edge to a node with
    no resolvable device already produces, and its ``data.l3`` is never parsed,
    so no inventory config lookup is made for it.

    Returns the canvas unchanged (the same object) when nothing is hidden.
    Otherwise returns a shallow copy with a filtered ``nodes`` list; the caller
    hands us a persisted ORM value, so nothing here mutates the input.
    """
    if not canvas:
        return canvas
    nodes = canvas.get("nodes") or []
    device_map = node_to_device_map(canvas)
    kept = [
        node
        for node in nodes
        if device_map.get(node.get("id")) is None
        or device_map[node.get("id")] in visible_device_ids
    ]
    if len(kept) == len(nodes):
        return canvas
    return {**canvas, "nodes": kept}


__all__ = [
    "canvas_save_changed",
    "canvas_save_projection",
    "classify_element_edge",
    "DEVICE_NODE_ALLOWED_KEYS",
    "EDGE_VIEW_KEYS",
    "EDITOR_VIEW_CANVAS_KEYS",
    "ELEMENT_NODE_TYPE",
    "edge_port_constraints",
    "is_device_node",
    "HYDRATED_DEVICE_KEPT_KEYS",
    "is_element_node",
    "LOAD_DERIVED_DEVICE_NODE_DATA_KEYS",
    "LOAD_DERIVED_DEVICE_NODE_KEYS",
    "NODE_VIEW_KEYS",
    "node_to_device_map",
    "PATH_CHECK_EDGE_DATA_KEYS",
    "node_to_element_map",
    "redact_invisible_device_nodes",
    "strip_device_nodes",
]
