"""Where the seed puts the nodes of a canvas: `seedtools.topologies.layout_positions`.

Every canvas `make seed`, the FRR demo, and `make seed-manual` store gets its node
positions from its links. These tests judge the positions with a geometry of their
own (not the module's `_drawn_clear`): no two node boxes overlap, and no straight
line between the centres of two linked nodes crosses a third node's box, for every
canvas the seed stores and for every graph of up to six nodes. They also pin the
Spine-leaf story canvas's shape (the switch alone on top, its two routers below
it, each with its own router under it) and that the positions depend only on the
links, never on their order or direction, so a rerun changes nothing.
"""

import itertools

import pytest

from seedtools.manual import HA_LINKS, SPINE_LINKS
from seedtools.topologies import (
    CANVAS_ORIGIN,
    COLUMN_PITCH,
    NODE_BOX,
    ROW_PITCH,
    SHAPE_CATALOG,
    _chain_edges,
    build_canvas,
    facing_handles,
    layout_positions,
)

WIDTH, HEIGHT = NODE_BOX
# The box a node is judged by: the drawn box with a few pixels of air round it.
AIR = 4


def _box(at: dict) -> tuple[float, float, float, float]:
    return (at["x"] - AIR, at["y"] - AIR, at["x"] + WIDTH + AIR, at["y"] + HEIGHT + AIR)


def _centre(at: dict) -> tuple[float, float]:
    return (at["x"] + WIDTH / 2, at["y"] + HEIGHT / 2)


def _segment_meets_box(p, q, box) -> bool:
    """Liang-Barsky clipping of the segment p to q against the box."""
    t_in, t_out = 0.0, 1.0
    dx, dy = q[0] - p[0], q[1] - p[1]
    for step, room in (
        (-dx, p[0] - box[0]),
        (dx, box[2] - p[0]),
        (-dy, p[1] - box[1]),
        (dy, box[3] - p[1]),
    ):
        if step == 0:
            if room < 0:
                return False
            continue
        t = room / step
        if step < 0:
            t_in = max(t_in, t)
        else:
            t_out = min(t_out, t)
        if t_in > t_out:
            return False
    return True


def _problems(count: int, links: list[tuple[int, int, str]]) -> list[str]:
    at = layout_positions(count, links)
    found = []
    for a, b in itertools.combinations(range(count), 2):
        ba, bb = _box(at[a]), _box(at[b])
        if ba[0] < bb[2] and bb[0] < ba[2] and ba[1] < bb[3] and bb[1] < ba[3]:
            found.append(f"nodes {a} and {b} overlap")
    for a, b, _layer in links:
        for c in range(count):
            if c not in (a, b) and _segment_meets_box(_centre(at[a]), _centre(at[b]), _box(at[c])):
                found.append(f"the line {a} to {b} crosses node {c}")
    return found


def _seeded_canvases() -> list[tuple[str, int, list[tuple[int, int, str]]]]:
    """Every node count and link list the seed builds a canvas from."""
    shapes = [(name, n, gen(n, layer)) for name, n, gen, layer in SHAPE_CATALOG]
    return [
        *shapes,
        ("chain of 2 (the broken pairs, the FRR demo)", 2, _chain_edges(2, "L2")),
        ("chain of 3 (Partial Mesh Gap, Half-Wired Chain)", 3, _chain_edges(3, "L2")),
        ("Spine-leaf (manual story)", 5, SPINE_LINKS),
        ("HA failover pair (manual story)", 4, HA_LINKS),
        ("VPC peering (manual story)", 1, []),
    ]


@pytest.mark.parametrize(
    ("count", "links"),
    [pytest.param(n, links, id=name) for name, n, links in _seeded_canvases()],
)
def test_no_seeded_canvas_has_touching_nodes_or_a_line_through_a_node(count, links):
    assert _problems(count, links) == []


def test_the_fork_storys_failover_line_crosses_no_node():
    """The fork story adds a line between the two DUTs (nodes 2 and 3) to the HA
    canvas as it was laid out without it."""
    at = layout_positions(4, HA_LINKS)
    p, q = _centre(at[2]), _centre(at[3])
    assert not any(_segment_meets_box(p, q, _box(at[c])) for c in (0, 1))


def _every_graph(max_nodes: int):
    for count in range(1, max_nodes + 1):
        pairs = list(itertools.combinations(range(count), 2))
        for mask in range(1 << len(pairs)):
            yield count, [(a, b, "L2") for i, (a, b) in enumerate(pairs) if mask >> i & 1]


def test_no_graph_of_up_to_six_nodes_has_touching_nodes_or_a_line_through_a_node():
    bad = [(count, links, p) for count, links in _every_graph(6) if (p := _problems(count, links))]
    assert bad == [], f"{len(bad)} graphs fail, the first: {bad[0]}"


def test_the_spine_leaf_story_reads_top_down():
    """The L3 switch alone on top, centred over its two uplink routers, and each of
    the two more routers right under the router it links to."""
    at = layout_positions(5, SPINE_LINKS)
    assert at == [
        {"x": CANVAS_ORIGIN + COLUMN_PITCH // 2, "y": CANVAS_ORIGIN},
        {"x": CANVAS_ORIGIN, "y": CANVAS_ORIGIN + ROW_PITCH},
        {"x": CANVAS_ORIGIN + COLUMN_PITCH, "y": CANVAS_ORIGIN + ROW_PITCH},
        {"x": CANVAS_ORIGIN, "y": CANVAS_ORIGIN + 2 * ROW_PITCH},
        {"x": CANVAS_ORIGIN + COLUMN_PITCH, "y": CANVAS_ORIGIN + 2 * ROW_PITCH},
    ]


def test_the_ha_story_puts_the_pair_on_top_and_the_unlinked_duts_below():
    assert layout_positions(4, HA_LINKS) == [
        {"x": CANVAS_ORIGIN, "y": CANVAS_ORIGIN},
        {"x": CANVAS_ORIGIN + COLUMN_PITCH, "y": CANVAS_ORIGIN},
        {"x": CANVAS_ORIGIN, "y": CANVAS_ORIGIN + ROW_PITCH},
        {"x": CANVAS_ORIGIN + COLUMN_PITCH, "y": CANVAS_ORIGIN + ROW_PITCH},
    ]


def test_a_chain_from_its_first_node_is_one_row_and_a_lone_node_sits_at_the_origin():
    assert layout_positions(3, _chain_edges(3, "L3")) == [
        {"x": CANVAS_ORIGIN + i * COLUMN_PITCH, "y": CANVAS_ORIGIN} for i in range(3)
    ]
    assert layout_positions(1, []) == [{"x": CANVAS_ORIGIN, "y": CANVAS_ORIGIN}]


def test_the_spine_leaf_story_in_pixels():
    """The picture the manual shows: 160 px between the router columns and 170 px
    between the rows, room for a line's layer badge and hop label."""
    assert [(p["x"], p["y"]) for p in layout_positions(5, SPINE_LINKS)] == [
        (310, 100),
        (100, 420),
        (520, 420),
        (100, 740),
        (520, 740),
    ]
    assert (COLUMN_PITCH - WIDTH, ROW_PITCH - HEIGHT) == (160, 170)


def test_a_full_mesh_of_four_is_a_kite_whose_cross_line_passes_above_the_fourth_node():
    links = [(a, b, "L2") for a, b in itertools.combinations(range(4), 2)]
    assert layout_positions(4, links) == [
        {"x": CANVAS_ORIGIN + COLUMN_PITCH, "y": CANVAS_ORIGIN},
        {"x": CANVAS_ORIGIN, "y": CANVAS_ORIGIN + ROW_PITCH},
        {"x": CANVAS_ORIGIN + COLUMN_PITCH, "y": CANVAS_ORIGIN + ROW_PITCH + ROW_PITCH // 2},
        {"x": CANVAS_ORIGIN + 2 * COLUMN_PITCH, "y": CANVAS_ORIGIN + ROW_PITCH},
    ]


def test_a_dual_homed_pair_puts_both_cores_on_top():
    at = layout_positions(4, [(2, 0, "L1"), (2, 1, "L1"), (3, 0, "L1"), (3, 1, "L1")])
    assert at[0]["y"] == at[1]["y"] == CANVAS_ORIGIN
    assert at[2]["y"] == at[3]["y"] == CANVAS_ORIGIN + ROW_PITCH


@pytest.mark.parametrize(("count", "links"), list(_every_graph(4)))
def test_the_positions_depend_only_on_the_links(count, links):
    """Reversed, turned round, or repeated links, and a second call, give the same
    positions, so a rerun of the seed computes the canvas it stored."""
    first = layout_positions(count, links)
    turned = [(b, a, layer) for a, b, layer in reversed(links)]
    assert layout_positions(count, turned + links) == first
    assert layout_positions(count, links) == first


def test_build_canvas_places_each_node_where_the_layout_says_and_faces_its_lines():
    ids = [f"d{i}" for i in range(5)]
    canvas = build_canvas(ids, SPINE_LINKS)
    assert [n["position"] for n in canvas["nodes"]] == layout_positions(5, SPINE_LINKS)
    nodes = {n["id"]: n for n in canvas["nodes"]}
    for edge in canvas["edges"]:
        handles = facing_handles(nodes[edge["source"]], nodes[edge["target"]])
        assert (edge["sourceHandle"], edge["targetHandle"]) == handles
    # Down the spine-leaf tree every line runs from a bottom handle to a top one.
    assert {(e["sourceHandle"], e["targetHandle"]) for e in canvas["edges"]} == {("bottom", "top")}
    assert build_canvas(ids, SPINE_LINKS) == canvas
