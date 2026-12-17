"""Topology canvases: the React Flow canvas builder, the named shape catalog,
and the 50-valid / 10-invalid demo topology seed.
"""

import math

import httpx

from .catalog import INVALID_TOPOLOGY_TARGET, VALID_TOPOLOGY_TARGET
from .client import BASE, fetch_all_items
from .pool import expect


def list_existing_topology_names(client: httpx.Client) -> dict[str, str]:
    """Every existing topology's name, mapped to its id (for idempotency).

    A name listed twice maps to the last one listed. A failed page raises
    SeedRequestError (fetch_all_items).
    """
    return {t["name"]: t["id"] for t in fetch_all_items(client, f"{BASE}/cabling/topologies")}


def _has_canvas(canvas: dict | None) -> bool:
    return bool((canvas or {}).get("nodes"))


def get_or_create_topology(
    client: httpx.Client,
    name: str,
    canvas_data: dict,
    existing_names: dict[str, str],
    description: str | None = None,
) -> str | None:
    """Create a topology by name if absent, then set its canvas_data.

    Returns the new topology id, or None if it already existed. A topology is
    complete when it exists with a canvas that has nodes (issue #1753): one that
    exists without one, as a run stopped between the create and the canvas save
    leaves it, gets `canvas_data` saved now, one read of the topology to find
    out, naming the revision that read answered (TOPO-EDIT-7). A canvas with nodes
    is never overwritten. Any answer but 201 to the
    create or 200 to the read or the save raises SeedRequestError. Adds a freshly
    created name to existing_names.
    """
    put_body: dict = {"canvas_data": canvas_data}
    if description is not None:
        put_body["description"] = description

    if name in existing_names:
        tid = existing_names[name]
        current = expect(client.get(f"{BASE}/cabling/topologies/{tid}"), {200}).json()
        if _has_canvas(current.get("canvas_data")):
            print(f"  Exists topology: {name}")
        else:
            # Names the revision just read (TOPO-EDIT-7): a canvas with no nodes is
            # still a stored canvas, which a save naming no revision cannot replace.
            put_body["expected_revision"] = current["revision"]
            expect(client.put(f"{BASE}/cabling/topologies/{tid}", json=put_body), {200})
            print(f"  Exists topology: {name}; saved its missing canvas")
        return None

    resp = expect(client.post(f"{BASE}/cabling/topologies", json={"name": name}), {201})
    tid = resp.json()["id"]
    put_body["expected_revision"] = resp.json()["revision"]
    expect(client.put(f"{BASE}/cabling/topologies/{tid}", json=put_body), {200})
    print(f"  Created topology: {name}")
    existing_names[name] = tid
    return tid


# Device-record fields the frontend DeviceNode reads. Mirrors the DeviceNodeData
# shape so seeded nodes are indistinguishable from hand-built (live-dropped) ones.
CANVAS_DEVICE_FIELDS = (
    "id",
    "name",
    "topology_type",
    "template_name",
    "template_icon",
    "status",
)


def _node_device_payload(device: dict) -> dict:
    """Project a full inventory device record onto the canvas device shape.

    Keeps only the fields DeviceNode renders, falling back to safe defaults for
    any the API omits so the node never carries a null where the component
    expects a value (name span, topology color, status badge).
    """
    payload = {field: device.get(field) for field in CANVAS_DEVICE_FIELDS}
    payload["id"] = device.get("id")
    payload["name"] = device.get("name") or ""
    payload["topology_type"] = device.get("topology_type") or "PHYSICAL"
    payload["status"] = device.get("status") or "AVAILABLE"
    return payload


# The box every seeded node is laid out as. The editor draws a seeded device node
# from about 180 to 260 px wide and about 140 px tall (an icon, the name, the
# topology badge, the template, and a status line), so each gets the widest box.
NODE_BOX = (260, 150)
# Centre to centre: the gaps (160 px across, 170 px down) hold a line's layer badge
# and hop label, or a bundle's "2 connections" label, clear of both nodes.
COLUMN_PITCH = 420
ROW_PITCH = 320
CANVAS_ORIGIN = 100


def layout_positions(count: int, edges: list[tuple[int, int, str]]) -> list[dict]:
    """The top-left position of each of `count` nodes, chosen from the links.

    Each connected group of nodes is laid out on its own, the groups side by side
    from left to right in the order of their lowest node, and nodes with no link
    go in one row below them all:

    - a chain whose lowest node is one of its ends is one row, in chain order;
    - a group whose nodes split into two sides with every node of one side linked
      to every node of the other, each side of at least two (a dual-homed pair, a
      small spine-leaf), is two rows: the side holding the lowest node on top, the
      other below at twice the spacing, so no two lines share a midpoint;
    - any other group is drawn in rows by its distance from its lowest node, that
      node alone on top, each node placed under the mean of its links in the row
      above; a row with a link between two nodes that are not neighbours in it
      drops every second node by half a row, so that line passes above them (a
      full mesh of four becomes a kite: one node on top, two side by side below
      it, and the fourth half a row lower, between them).

    A group so laid out whose boxes (NODE_BOX) come within CLEARANCE of each other,
    or with a straight line between two linked nodes that comes within CLEARANCE of
    a third node's box, is put on a circle instead (`_circle`), which keeps both
    clear for any links. No group the seed builds needs the circle.

    Pure and deterministic: the same count and links always give the same
    positions, whatever order the links come in."""
    links: dict[int, set[int]] = {i: set() for i in range(count)}
    for a, b, *_ in edges:
        if a != b and a in links and b in links:
            links[a].add(b)
            links[b].add(a)
    centres: dict[int, tuple[float, float]] = {}
    loners: list[int] = []
    left = 0.0
    for start in range(count):
        if start in centres or start in loners:
            continue
        group = _linked_group(start, links)
        if len(group) == 1:
            loners.append(start)
            continue
        placed = _place_group(group, links)
        for node, (x, y) in placed.items():
            centres[node] = (left + x, y)
        left += max(x for x, _ in placed.values()) + COLUMN_PITCH
    below = max((y for _, y in centres.values()), default=-ROW_PITCH) + ROW_PITCH
    for i, node in enumerate(loners):
        centres[node] = (i * COLUMN_PITCH, below)
    return [
        {"x": CANVAS_ORIGIN + round(centres[i][0]), "y": CANVAS_ORIGIN + round(centres[i][1])}
        for i in range(count)
    ]


def _linked_group(start: int, links: dict[int, set[int]]) -> list[int]:
    found, todo = {start}, [start]
    while todo:
        for other in links[todo.pop()]:
            if other not in found:
                found.add(other)
                todo.append(other)
    return sorted(found)


def _rows_at(rows: list[list[int]], pitches: list[float]) -> dict[int, tuple[float, float]]:
    """Each row centred on x = 0 at its own pitch, ROW_PITCH apart."""
    at = {}
    for r, (row, pitch) in enumerate(zip(rows, pitches, strict=True)):
        for i, node in enumerate(row):
            at[node] = ((i - (len(row) - 1) / 2) * pitch, r * ROW_PITCH)
    return at


def _place_group(group: list[int], links: dict[int, set[int]]) -> dict[int, tuple[float, float]]:
    """Centres for one connected group (see `layout_positions`), the leftmost at
    x = 0 and the topmost at y = 0."""
    root = group[0]
    pairs = sum(len(links[n]) for n in group) // 2
    if pairs == len(group) - 1 and len(links[root]) == 1 and all(len(links[n]) <= 2 for n in group):
        chain = [root]
        while len(chain) < len(group):
            chain.append(next(n for n in links[chain[-1]] if n not in chain))
        at = _rows_at([chain], [COLUMN_PITCH])
    elif sides := _two_full_sides(group, links, pairs):
        at = _rows_at(list(sides), [COLUMN_PITCH, 2 * COLUMN_PITCH])
    else:
        at = _rows_by_distance(root, links)
    if not _drawn_clear(at, links):
        at = _circle(group)
    leftmost, topmost = min(x for x, _ in at.values()), min(y for _, y in at.values())
    return {node: (x - leftmost, y - topmost) for node, (x, y) in at.items()}


# How far every node's box is kept from another box and from a line it is not on.
CLEARANCE = 8


def _drawn_clear(at: dict[int, tuple[float, float]], links: dict[int, set[int]]) -> bool:
    """True when no two node boxes come within CLEARANCE of each other and no
    straight line between the centres of two linked nodes comes within CLEARANCE of
    a third node's box."""
    half_w, half_h = NODE_BOX[0] / 2 + CLEARANCE, NODE_BOX[1] / 2 + CLEARANCE
    nodes = sorted(at)
    for i, a in enumerate(nodes):
        for b in nodes[i + 1 :]:
            if abs(at[a][0] - at[b][0]) < 2 * half_w and abs(at[a][1] - at[b][1]) < 2 * half_h:
                return False
    for a in nodes:
        for b in links[a]:
            for c in nodes:
                if a < b and c not in (a, b) and _crosses(at[a], at[b], at[c], half_w, half_h):
                    return False
    return True


def _crosses(p: tuple, q: tuple, centre: tuple, half_w: float, half_h: float) -> bool:
    """True when the segment p to q meets the box of that half size round `centre`
    (clipping the segment's parameter range to the box on each axis)."""
    low, high = 0.0, 1.0
    for start, delta, mid, half in (
        (p[0], q[0] - p[0], centre[0], half_w),
        (p[1], q[1] - p[1], centre[1], half_h),
    ):
        if delta == 0:
            if abs(start - mid) >= half:
                return False
            continue
        t1, t2 = (mid - half - start) / delta, (mid + half - start) / delta
        low, high = max(low, min(t1, t2)), min(high, max(t1, t2))
        if low >= high:
            return False
    return True


def _circle(group: list[int]) -> dict[int, tuple[float, float]]:
    """The fallback: the group's nodes on a circle, the lowest at the top, the rest
    clockwise in order, the radius large enough that no box touches another and a
    line between two nodes keeps every other box (its half-diagonal plus
    CLEARANCE) clear of it."""
    n = len(group)
    reach = math.hypot(NODE_BOX[0] / 2 + CLEARANCE, NODE_BOX[1] / 2 + CLEARANCE)
    step = 2 * math.pi / n
    radius = max(reach / (1 - math.cos(step)), reach / math.sin(step / 2), ROW_PITCH)
    return {
        node: (radius * math.sin(i * step), -radius * math.cos(i * step))
        for i, node in enumerate(group)
    }


def _two_full_sides(
    group: list[int], links: dict[int, set[int]], pairs: int
) -> tuple[list[int], list[int]] | None:
    side, todo = {group[0]: 0}, [group[0]]
    while todo:
        node = todo.pop()
        for other in links[node]:
            if other not in side:
                side[other] = 1 - side[node]
                todo.append(other)
    top = [n for n in group if side[n] == 0]
    bottom = [n for n in group if side[n] == 1]
    full = all(links[n] == set(bottom) for n in top) and pairs == len(top) * len(bottom)
    return (top, bottom) if full and len(top) >= 2 and len(bottom) >= 2 else None


def _rows_by_distance(root: int, links: dict[int, set[int]]) -> dict[int, tuple[float, float]]:
    rows, row_of = [[root]], {root: 0}
    while True:
        below = sorted({o for n in rows[-1] for o in links[n] if o not in row_of})
        if not below:
            break
        row_of.update(dict.fromkeys(below, len(rows)))
        rows.append(below)
    at: dict[int, tuple[float, float]] = {}
    top = 0.0
    for r, row in enumerate(rows):
        want = {
            n: sum(at[o][0] for o in links[n] if row_of[o] == r - 1)
            / max(1, sum(1 for o in links[n] if row_of[o] == r - 1))
            for n in row
        }
        row.sort(key=lambda n: (want[n], n))
        centre = sum(want.values()) / len(row)
        place = {n: i for i, n in enumerate(row)}
        skips = any(abs(place[n] - place[o]) > 1 for n in row for o in links[n] if o in place)
        for i, n in enumerate(row):
            drop = ROW_PITCH / 2 if skips and i % 2 else 0
            at[n] = (centre + (i - (len(row) - 1) / 2) * COLUMN_PITCH, top + drop)
        top += ROW_PITCH * (1.5 if skips else 1)
    return at


def build_canvas(
    device_ids: list[str | None],
    edges: list[tuple[int, int, str]],
    device_lookup: dict[str, dict] | None = None,
) -> dict:
    """Build a React Flow canvas_data dict mirroring the editor output.

    device_ids[i] is the device UUID for node i, or None to emit a node with
    empty data (which forces missing_device on any edge touching it). edges is a
    list of (source_index, target_index, layer) tuples. Node ids are React Flow
    ids ("n0", "n1", ...), distinct from device UUIDs; edges reference node ids.
    Positions come from the links (`layout_positions`).

    device_lookup maps device UUID to the full inventory record. When present,
    each non-None node gets the full device payload (name, topology_type,
    template_name, status, ...) plus the same label/topologyType the live drop
    path sets, and "type": "deviceNode" so React Flow renders the custom
    DeviceNode instead of its blank default node. A node whose device id is None
    (or missing from the lookup) emits an empty- or thin-data node, still typed
    "deviceNode"; a None slot intentionally forces missing_device on any edge
    touching it. Each edge is built by `layer_edge`.
    """
    device_lookup = device_lookup or {}
    positions = layout_positions(len(device_ids), edges)
    nodes: list[dict] = []
    for i, dev_id in enumerate(device_ids):
        node: dict = {"id": f"n{i}", "type": "deviceNode", "position": positions[i]}
        if dev_id is None:
            node["data"] = {}
        else:
            device = device_lookup.get(dev_id)
            if device is None:
                # No record available: keep a thin reference so the load-time
                # hydration in the editor can still fill it in by id.
                node["data"] = {"device": {"id": dev_id}}
            else:
                payload = _node_device_payload(device)
                node["data"] = {
                    "device": payload,
                    "label": payload["name"],
                    "topologyType": payload["topology_type"],
                }
        nodes.append(node)

    edge_list = [
        layer_edge(f"e{j}", nodes[source], nodes[target], layer)
        for j, (source, target, layer) in enumerate(edges)
    ]
    return {"nodes": nodes, "edges": edge_list}


def facing_handles(source: dict, target: dict) -> tuple[str, str]:
    """The handles of a line between two device nodes, each on the side facing the
    other: the editor's `facingHandles` (frontend/src/lib/canvasConnect.ts), which
    Connect selected uses. It compares the nodes' centres; a node the editor has not
    measured has the nominal size, so between two such nodes the centres differ by
    their positions. A position that is not an object with numeric `x` and `y` reads
    as the origin, as the editor draws it (`canvasPosition`). A larger horizontal than
    vertical distance picks the right and left sides, otherwise (a tie included) the
    bottom and top."""
    (sx, sy), (tx, ty) = _drawn_position(source), _drawn_position(target)
    dx, dy = tx - sx, ty - sy
    if abs(dx) > abs(dy):
        return ("right", "left") if dx > 0 else ("left", "right")
    return ("bottom", "top") if dy >= 0 else ("top", "bottom")


def _drawn_position(node: dict) -> tuple[float, float]:
    at = node.get("position")
    if isinstance(at, dict):
        x, y = at.get("x"), at.get("y")
        if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (x, y)):
            if math.isfinite(x) and math.isfinite(y):
                return float(x), float(y)
    return 0.0, 0.0


def layer_edge(edge_id: str, source: dict, target: dict, layer: str) -> dict:
    """A line between two device nodes in the shape the editor gives a line a user
    draws: type `layerEdge` (without it React Flow draws a plain grey line with no
    layer badge and no hop label), a source and a target handle (here the facing
    ones Connect selected picks, `facing_handles`; with none, React Flow starts both
    ends at the top handle), and `data` holding the layer and `pathValid: None`,
    which the editor replaces with the pathfind answer once the canvas is open. It
    names no port, as the seed's lines never did, so the line is judged by its device
    pair."""
    source_handle, target_handle = facing_handles(source, target)
    return {
        "id": edge_id,
        "source": source["id"],
        "target": target["id"],
        "sourceHandle": source_handle,
        "targetHandle": target_handle,
        "type": "layerEdge",
        "data": {"layer": layer, "pathValid": None},
    }


def _chain_edges(n: int, layer: str) -> list[tuple[int, int, str]]:
    """Linear chain: 0-1-2-...-(n-1)."""
    return [(i, i + 1, layer) for i in range(n - 1)]


def _star_edges(n: int, layer: str) -> list[tuple[int, int, str]]:
    """Star: node 0 is the hub, all others connect to it."""
    return [(0, i, layer) for i in range(1, n)]


def _ring_edges(n: int, layer: str) -> list[tuple[int, int, str]]:
    """Ring: chain with a wrap-around edge back to node 0."""
    return [(i, (i + 1) % n, layer) for i in range(n)]


def _full_mesh_edges(n: int, layer: str) -> list[tuple[int, int, str]]:
    """Full mesh: every pair of nodes connected once."""
    return [(a, b, layer) for a in range(n) for b in range(a + 1, n)]


def _dual_homed_edges(n: int, layer: str) -> list[tuple[int, int, str]]:
    """Dual-homed: nodes 0,1 are cores; 2,3 are leaves, each to both cores."""
    return [(2, 0, layer), (2, 1, layer), (3, 0, layer), (3, 1, layer)]


# Curated named shapes: (name, node_count, edge_generator, layer). Expanded into
# exactly VALID_TOPOLOGY_TARGET topologies by cycling sets and slicing the device
# pool by a rolling offset, so each variant uses different devices.
SHAPE_CATALOG = [
    ("Dual-Homed Pair", 4, _dual_homed_edges, "L1"),
    ("Linear Chain 3-Node", 3, _chain_edges, "L2"),
    ("Linear Chain 5-Node", 5, _chain_edges, "L2"),
    ("Star - Core Switch", 5, _star_edges, "L1"),
    ("Star - Access Layer", 6, _star_edges, "L2"),
    ("L2 Access Ring", 5, _ring_edges, "L2"),
    ("Spine-Leaf 4-Node", 4, _dual_homed_edges, "L3"),
    ("Three-Tier Web/App/DB", 3, _chain_edges, "L3"),
    ("Firewall Sandwich", 3, _chain_edges, "L3"),
    ("Full Mesh Quad", 4, _full_mesh_edges, "L2"),
    ("Point-to-Point Link", 2, _chain_edges, "L1"),
    ("Hub-and-Spoke 6", 6, _star_edges, "L1"),
    ("Backbone Ring 6", 6, _ring_edges, "L2"),
    ("Collapsed Core Pair", 2, _chain_edges, "L3"),
    ("Edge-to-Hub Uplink", 2, _chain_edges, "L1"),
    ("Leaf Triangle", 3, _ring_edges, "L2"),
    ("Quad Mesh Core", 4, _full_mesh_edges, "L3"),
    ("Two-Tier Distribution", 5, _star_edges, "L2"),
]


def seed_topologies(
    client: httpx.Client,
    edge_switch_ids: list[str],
    hub_switch_ids: list[str],
    l2_switch_ids: list[str],
    l2_hub_switch_ids: list[str],
    isolated_device_ids: list[str],
) -> tuple[int, int]:
    """Seed exactly 50 valid and 10 invalid demo lab topologies.

    Returns (valid_count, invalid_count), counting intended topologies whether
    freshly created or already present, so the summary is stable across re-runs;
    every one counted exists with a canvas on return (get_or_create_topology).
    """
    existing_names = list_existing_topology_names(client)

    # Build an id to full-record lookup once, so every canvas node carries the
    # device fields the frontend DeviceNode renders (name, topology_type,
    # template_name, status). The inventory API is the source of truth here, the
    # same data the editor's load-time hydration fetches. Devices missing from
    # the map degrade to a thin {"device": {"id": ...}} node (still hydratable).
    device_lookup: dict[str, dict] = {
        d["id"]: d for d in fetch_all_items(client, f"{BASE}/inventory/devices")
    }

    # Pool of guaranteed-cabled, mutually reachable devices: switch infrastructure
    # ONLY. Every L1/L2 edge and hub switch is deterministically cabled and the
    # whole fabric is one connected component (verified live), so any two switches
    # are mutually reachable. DUTs are deliberately NOT included: the L1 cabling
    # pass exhausts edge-switch ports, so many DUTs (including front-of-list
    # clients) end up uncabled and would make a "valid" topology validate as
    # no_path. 61 switches is ample for 50 topologies of at most 6 nodes.
    cabled_pool = edge_switch_ids + hub_switch_ids + l2_switch_ids + l2_hub_switch_ids
    if len(cabled_pool) < 2:
        print("  Skipping topologies: fewer than 2 cabled devices available")
        return (0, 0)

    pool_len = len(cabled_pool)
    valid_count = 0
    offset = 0
    first_valid_id: str | None = None
    for set_num in range(1, 99):
        if valid_count >= VALID_TOPOLOGY_TARGET:
            break
        for base_name, n, gen, layer in SHAPE_CATALOG:
            if valid_count >= VALID_TOPOLOGY_TARGET:
                break
            name = base_name if set_num == 1 else f"{base_name} (Set {set_num})"
            node_devices: list[str | None] = [
                cabled_pool[(offset + i) % pool_len] for i in range(n)
            ]
            canvas = build_canvas(node_devices, gen(n, layer), device_lookup)
            tid = get_or_create_topology(
                client, name, canvas, existing_names, description="Demo lab topology"
            )
            if first_valid_id is None and tid is not None:
                first_valid_id = tid
            valid_count += 1
            offset = (offset + n) % pool_len

    # Invalid topologies. no_path uses an isolated (uncabled) endpoint;
    # missing_device uses a node with empty data (None slot).
    invalid_specs: list[tuple[str, list[str | None], list[tuple[int, int, str]]]] = []

    def _iso(i: int) -> str:
        return isolated_device_ids[i % len(isolated_device_ids)]

    if isolated_device_ids:
        invalid_specs.extend(
            [
                (
                    "BROKEN - Unreachable Cross-Fabric",
                    [cabled_pool[0], _iso(0)],
                    [(0, 1, "L2")],
                ),
                ("BROKEN - Isolated Leaf", [cabled_pool[1 % pool_len], _iso(1)], [(0, 1, "L1")]),
                ("BROKEN - Orphan Node Link", [_iso(2), _iso(3)], [(0, 1, "L3")]),
                ("BROKEN - Dangling Uplink", [cabled_pool[2 % pool_len], _iso(4)], [(0, 1, "L1")]),
                (
                    "BROKEN - Partial Mesh Gap",
                    [cabled_pool[3 % pool_len], cabled_pool[4 % pool_len], _iso(5)],
                    [(0, 1, "L2"), (1, 2, "L2")],
                ),
                ("BROKEN - Stranded Pair", [_iso(0), _iso(1)], [(0, 1, "L2")]),
            ]
        )
    invalid_specs.extend(
        [
            ("BROKEN - Missing Device Ref", [cabled_pool[0], None], [(0, 1, "L2")]),
            ("BROKEN - Empty Node", [None, cabled_pool[1 % pool_len]], [(0, 1, "L1")]),
            ("BROKEN - Two Empty Nodes", [None, None], [(0, 1, "L3")]),
            (
                "BROKEN - Half-Wired Chain",
                [cabled_pool[2 % pool_len], None, cabled_pool[3 % pool_len]],
                [(0, 1, "L2"), (1, 2, "L2")],
            ),
        ]
    )

    invalid_count = 0
    first_invalid_id: str | None = None
    for name, node_devices, edges in invalid_specs[:INVALID_TOPOLOGY_TARGET]:
        canvas = build_canvas(node_devices, edges, device_lookup)
        tid = get_or_create_topology(
            client, name, canvas, existing_names, description="Deliberately invalid demo topology"
        )
        if first_invalid_id is None and tid is not None:
            first_invalid_id = tid
        invalid_count += 1

    # Self-check: validate one fresh sample of each kind. The verdicts are
    # printed, not judged (the demo needs only the canvases); the requests must
    # answer 200 like every other.
    if first_valid_id and first_invalid_id:
        v = expect(client.post(f"{BASE}/cabling/topologies/{first_valid_id}/validate"), {200})
        iv = expect(client.post(f"{BASE}/cabling/topologies/{first_invalid_id}/validate"), {200})
        print(
            f"  Self-check: the sample valid topology validates as valid={v.json()['valid']}, "
            f"the sample invalid one as valid={iv.json()['valid']}"
        )

    print(f"  {valid_count} valid, {invalid_count} invalid topologies")
    return (valid_count, invalid_count)
