"""Unit tests for the demo-seed canvas builder (seedtools.topologies.build_canvas).

These are pure, stack-free tests: they import the seed package and exercise
build_canvas directly. They guard the fix for issue #108, where seeded canvas
nodes lacked type "deviceNode" (so React Flow rendered its blank default node)
and carried only a thin {"device": {"id": ...}} reference (so the custom
DeviceNode had no name/topology_type to render).
"""

import pytest

from seedtools.topologies import build_canvas, facing_handles, layer_edge


def _device(did: str, **overrides) -> dict:
    base = {
        "id": did,
        "name": f"switch-{did}",
        "topology_type": "PHYSICAL",
        "template_name": "L1 Switch",
        "template_icon": None,
        "status": "AVAILABLE",
        # Extra inventory fields that must NOT bleed into the canvas payload.
        "field_data": {"ip": "10.0.0.1"},
        "driver_id": None,
    }
    base.update(overrides)
    return base


def test_every_node_has_device_node_type():
    lookup = {"a": _device("a"), "b": _device("b")}
    canvas = build_canvas(["a", "b"], [(0, 1, "L2")], lookup)

    assert [n["id"] for n in canvas["nodes"]] == ["n0", "n1"]
    for node in canvas["nodes"]:
        assert node["type"] == "deviceNode"


def test_populated_node_carries_full_device_payload():
    lookup = {"a": _device("a", name="L1-Edge-01", topology_type="PHYSICAL")}
    canvas = build_canvas(["a"], [], lookup)

    data = canvas["nodes"][0]["data"]
    device = data["device"]
    assert device["id"] == "a"
    assert device["name"] == "L1-Edge-01"
    assert device["topology_type"] == "PHYSICAL"
    assert device["template_name"] == "L1 Switch"
    assert device["status"] == "AVAILABLE"
    # The label/topologyType mirror the live drop path exactly.
    assert data["label"] == "L1-Edge-01"
    assert data["topologyType"] == "PHYSICAL"
    # Only the canvas shape fields are embedded, not the whole inventory record.
    assert "field_data" not in device
    assert "driver_id" not in device


def test_none_slot_emits_typed_empty_node():
    # A None device id is an intentional missing-device slot: empty data, but the
    # node must still be typed so it renders via DeviceNode (gray/missing), not as
    # a blank React Flow default node.
    canvas = build_canvas([None], [], {})
    node = canvas["nodes"][0]
    assert node["type"] == "deviceNode"
    assert node["data"] == {}


def test_unknown_device_id_falls_back_to_thin_reference():
    # Id not in the lookup (e.g. a device that vanished between fetch and build):
    # keep a thin reference so load-time hydration can still fill it in by id.
    canvas = build_canvas(["ghost"], [], {"other": _device("other")})
    node = canvas["nodes"][0]
    assert node["type"] == "deviceNode"
    assert node["data"] == {"device": {"id": "ghost"}}


def test_missing_lookup_defaults_keep_node_renderable():
    # A device record missing name/topology_type/status must not produce nulls
    # where DeviceNode expects strings (empty name span, color fallback, badge).
    lookup = {"a": {"id": "a"}}
    canvas = build_canvas(["a"], [], lookup)
    device = canvas["nodes"][0]["data"]["device"]
    assert device["name"] == ""
    assert device["topology_type"] == "PHYSICAL"
    assert device["status"] == "AVAILABLE"


def test_omitting_lookup_preserves_thin_reference():
    # Backward-compatible call without a lookup must not throw and must keep the
    # node hydratable (thin device id reference), still typed.
    canvas = build_canvas(["a", None], [(0, 1, "L1")])
    nodes = canvas["nodes"]
    assert nodes[0]["type"] == "deviceNode"
    assert nodes[0]["data"] == {"device": {"id": "a"}}
    assert nodes[1]["data"] == {}


def test_edges_unchanged_by_node_payload():
    canvas = build_canvas(["a", "b"], [(0, 1, "L3")], {"a": _device("a"), "b": _device("b")})
    assert canvas["edges"] == [
        {
            "id": "e0",
            "source": "n0",
            "target": "n1",
            "sourceHandle": "right",
            "targetHandle": "left",
            "type": "layerEdge",
            "data": {"layer": "L3", "pathValid": None},
        }
    ]


def _at(x, y, node_id="n"):
    return {"id": node_id, "position": {"x": x, "y": y}}


@pytest.mark.parametrize(
    ("target", "handles"),
    [
        ((300, 120), ("right", "left")),
        ((-300, 120), ("left", "right")),
        ((10, 200), ("bottom", "top")),
        ((10, -200), ("top", "bottom")),
        ((150, 150), ("bottom", "top")),
        ((-150, -150), ("top", "bottom")),
        ((0, 0), ("bottom", "top")),
    ],
    ids=["right", "left", "below", "above", "diagonal down", "diagonal up", "same place"],
)
def test_a_line_leaves_each_node_on_the_side_facing_the_other(target, handles):
    # The editor's facingHandles (frontend/src/lib/canvasConnect.ts): a larger
    # horizontal distance picks right and left, otherwise (a tie included) bottom and top.
    assert facing_handles(_at(0, 0), _at(*target)) == handles


@pytest.mark.parametrize(
    "position",
    [None, "1,2", {"x": 1}, {"x": "1", "y": 2}, {"x": True, "y": 2}, {"x": float("nan"), "y": 2}],
    ids=["none", "text", "no y", "text x", "boolean x", "not finite"],
)
def test_a_position_the_editor_cannot_draw_reads_as_the_origin(position):
    assert facing_handles({"position": position}, _at(-50, 0)) == ("left", "right")
    assert facing_handles({"position": position}, _at(0, 50)) == ("bottom", "top")


def test_a_line_is_what_the_editor_writes_for_a_drawn_line():
    edge = layer_edge("e9", _at(0, 300, "n2"), _at(0, 0, "n7"), "L1")
    assert edge == {
        "id": "e9",
        "source": "n2",
        "target": "n7",
        "sourceHandle": "top",
        "targetHandle": "bottom",
        "type": "layerEdge",
        "data": {"layer": "L1", "pathValid": None},
    }
