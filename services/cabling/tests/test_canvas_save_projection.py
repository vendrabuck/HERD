"""Unit tests for app.services.canvas_nodes.canvas_save_projection (issue #1658).

Pure-function tests: no DB, no HTTP. The projection is what a topology PUT and an
import update compare to decide whether a save changed the canvas; the route-level
proof is in test_topology_versions.py, test_topologies.py, and test_bulk.py.

The space: every field the projection drops, alone and all together, must leave the
projection equal; every field it keeps must make it differ, alone and alongside every
dropped field; a node the load does not hydrate keeps the fields it would drop on a
hydrated one; and a canvas of any shape is compared, never mutated, and projects the
same twice.
"""

from __future__ import annotations

import copy
from collections.abc import Callable

import pytest
from app.services.canvas_nodes import (
    DEVICE_NODE_ALLOWED_KEYS,
    EDGE_VIEW_KEYS,
    EDITOR_VIEW_CANVAS_KEYS,
    LOAD_DERIVED_DEVICE_KEYS,
    LOAD_DERIVED_DEVICE_NODE_DATA_KEYS,
    LOAD_DERIVED_DEVICE_NODE_TYPE,
    NODE_VIEW_KEYS,
    PATH_CHECK_EDGE_DATA_KEYS,
    canvas_save_projection,
)

DEV_A = "11111111-1111-1111-1111-111111111111"
DEV_B = "22222222-2222-2222-2222-222222222222"
ELEMENT_ID = "33333333-3333-3333-3333-333333333333"


def _device(device_id: str, name: str) -> dict:
    return {
        "id": device_id,
        "name": name,
        "topology_type": "PHYSICAL",
        "connection_type": "Layer 3 Switch",
        "status": "AVAILABLE",
        "template_name": "Generic Switch",
        "template_icon": "switch.svg",
    }


def _canvas() -> dict:
    """A canvas as the editor saves it: two hydrated device nodes (one with a
    route), a network element, a device-to-device line with its path status, an
    element attachment, and the layer tool's setting."""
    return {
        "nodes": [
            {
                "id": "n1",
                "type": "deviceNode",
                "position": {"x": 0, "y": 0},
                "data": {
                    "device": _device(DEV_A, "leaf-a"),
                    "label": "leaf-a",
                    "topologyType": "PHYSICAL",
                    "l3": {"routes": [{"destination": "10.0.0.0/24", "interface": "eth1"}]},
                },
            },
            {
                "id": "n2",
                "type": "deviceNode",
                "position": {"x": 300, "y": 0},
                "data": {
                    "device": _device(DEV_B, "leaf-b"),
                    "label": "leaf-b",
                    "topologyType": "PHYSICAL",
                },
            },
            {
                "id": "el",
                "type": "networkElementNode",
                "position": {"x": 150, "y": 200},
                "data": {
                    "element": {
                        "id": ELEMENT_ID,
                        "element_type": "vlan_segment",
                        "label": "VLAN 10",
                        "attrs": {},
                    }
                },
            },
        ],
        "edges": [
            {
                "id": "e1",
                "source": "n1",
                "target": "n2",
                "type": "layerEdge",
                "sourceHandle": "right",
                "targetHandle": "left",
                "data": {
                    "layer": "L1",
                    "sourcePort": "p-a1",
                    "targetPort": "p-b1",
                    "source_port_name": "eth1",
                    "target_port_name": "eth2",
                    "portsCabled": True,
                    "pathValid": True,
                    "pathHopCount": 1,
                },
            },
            {
                "id": "e2",
                "source": "n1",
                "target": "el",
                "type": "layerEdge",
                "data": {"layer": "L2", "source_port_name": "eth3"},
            },
        ],
        "selectedEdgeLayer": "L2",
    }


Edit = Callable[[dict], None]


def _node(canvas: dict, node_id: str) -> dict:
    return next(n for n in canvas["nodes"] if n["id"] == node_id)


def _edge(canvas: dict, edge_id: str) -> dict:
    return next(e for e in canvas["edges"] if e["id"] == edge_id)


def _set(path: Callable[[dict], dict], key: str, value: object) -> Edit:
    def edit(canvas: dict) -> None:
        path(canvas)[key] = value

    return edit


def _drop(path: Callable[[dict], dict], key: str) -> Edit:
    def edit(canvas: dict) -> None:
        path(canvas).pop(key, None)

    return edit


def _n1_device(canvas: dict) -> dict:
    return _node(canvas, "n1")["data"]["device"]


def _n1_data(canvas: dict) -> dict:
    return _node(canvas, "n1")["data"]


def _n1(canvas: dict) -> dict:
    return _node(canvas, "n1")


def _e1(canvas: dict) -> dict:
    return _edge(canvas, "e1")


def _e1_data(canvas: dict) -> dict:
    return _edge(canvas, "e1")["data"]


def _top(canvas: dict) -> dict:
    return canvas


# What the load, the path check, React Flow, and the layer tool write: each one
# alone leaves the projection equal.
DROPPED: list[tuple[str, Edit]] = [
    *[
        (f"device {k} changed", _set(_n1_device, k, f"other-{k}"))
        for k in sorted(LOAD_DERIVED_DEVICE_KEYS)
    ],
    *[(f"device {k} missing", _drop(_n1_device, k)) for k in sorted(LOAD_DERIVED_DEVICE_KEYS)],
    *[
        (f"node data {k} changed", _set(_n1_data, k, f"other-{k}"))
        for k in sorted(LOAD_DERIVED_DEVICE_NODE_DATA_KEYS)
    ],
    *[
        (f"node data {k} missing", _drop(_n1_data, k))
        for k in sorted(LOAD_DERIVED_DEVICE_NODE_DATA_KEYS)
    ],
    ("node type missing", _drop(_n1, "type")),
    ("node type null", _set(_n1, "type", None)),
    *[(f"node view {k} added", _set(_n1, k, True)) for k in sorted(NODE_VIEW_KEYS)],
    *[
        (f"element node view {k} added", _set(lambda c: _node(c, "el"), k, True))
        for k in sorted(NODE_VIEW_KEYS)
    ],
    ("path valid flipped", _set(_e1_data, "pathValid", False)),
    ("path hop count changed", _set(_e1_data, "pathHopCount", 4)),
    ("path valid null", _set(_e1_data, "pathValid", None)),
    *[(f"edge data {k} missing", _drop(_e1_data, k)) for k in sorted(PATH_CHECK_EDGE_DATA_KEYS)],
    (
        "path status added to a line that had none",
        _set(lambda c: _edge(c, "e2")["data"], "pathValid", True),
    ),
    *[(f"edge view {k} added", _set(_e1, k, {"stroke": "red"})) for k in sorted(EDGE_VIEW_KEYS)],
    ("selected layer changed", _set(_top, "selectedEdgeLayer", "L3")),
    ("selected layer missing", _drop(_top, "selectedEdgeLayer")),
    ("viewport added", _set(_top, "viewport", {"x": 10, "y": 20, "zoom": 1.5})),
]


def _all_dropped(canvas: dict) -> None:
    for _, edit in DROPPED:
        # Two edits of the same key (changed, then missing) leave the last one;
        # every key is still touched.
        edit(canvas)


# Everything a user changes on the canvas, and every other key: each one alone
# makes the projection differ.
KEPT: list[tuple[str, Edit]] = [
    ("node moved", _set(_n1, "position", {"x": 0, "y": 40})),
    ("node moved by a hair", _set(_n1, "position", {"x": 0.0001, "y": 0})),
    ("node id changed", _set(_n1, "id", "n9")),
    (
        "node added",
        lambda c: c["nodes"].append(
            {
                "id": "n3",
                "type": "deviceNode",
                "position": {"x": 1, "y": 1},
                "data": {"device": _device(DEV_B, "x")},
            }
        ),
    ),
    ("node removed", lambda c: c["nodes"].pop(1)),
    ("nodes reordered", lambda c: c["nodes"].reverse()),
    ("device id changed", _set(_n1_device, "id", DEV_B)),
    ("device role added", _set(_n1_device, "role", "spine")),
    ("route changed", _set(_n1_data, "l3", {"routes": []})),
    ("route removed", _drop(_n1_data, "l3")),
    ("AI proposal flag set", _set(_n1_data, "isProposal", True)),
    ("another data key added", _set(_n1_data, "note", "x")),
    ("node type changed to an element", _set(_n1, "type", "networkElementNode")),
    ("node type changed to a placeholder", _set(_n1, "type", "dynamicPlaceholderNode")),
    ("element renamed", _set(lambda c: _node(c, "el")["data"]["element"], "label", "VLAN 20")),
    (
        "element type changed",
        _set(lambda c: _node(c, "el")["data"]["element"], "element_type", "other"),
    ),
    ("edge removed", lambda c: c["edges"].pop(0)),
    (
        "edge added",
        lambda c: c["edges"].append(
            {"id": "e3", "source": "n2", "target": "el", "data": {"layer": "L2"}}
        ),
    ),
    ("edge id changed", _set(_e1, "id", "e9")),
    ("edge source changed", _set(_e1, "source", "el")),
    ("edge target changed", _set(_e1, "target", "n1")),
    ("edge source handle changed", _set(_e1, "sourceHandle", "bottom")),
    ("edge target handle changed", _set(_e1, "targetHandle", "top")),
    ("edge type changed", _set(_e1, "type", "default")),
    ("edge layer changed", _set(_e1_data, "layer", "L2")),
    ("edge source port id changed", _set(_e1_data, "sourcePort", "p-a2")),
    ("edge target port id changed", _set(_e1_data, "targetPort", "p-b2")),
    ("edge source port name changed", _set(_e1_data, "source_port_name", "eth9")),
    ("edge target port name changed", _set(_e1_data, "target_port_name", "eth9")),
    ("edge ports cabled flipped", _set(_e1_data, "portsCabled", False)),
    ("edge AI proposal flag set", _set(_e1_data, "isProposal", True)),
    ("edge data removed", _drop(_e1, "data")),
    ("another top-level key added", _set(_top, "meta", {"k": 1})),
    ("nodes removed", _drop(_top, "nodes")),
]


def _apply(*edits: Edit) -> dict:
    canvas = _canvas()
    for edit in edits:
        edit(canvas)
    return canvas


@pytest.mark.parametrize(("label", "edit"), DROPPED, ids=[label for label, _ in DROPPED])
def test_a_dropped_field_alone_leaves_the_projection_equal(label, edit):
    before = _canvas()
    after = _apply(edit)
    assert after != before, f"the edit {label!r} changed nothing; the case proves nothing"
    assert canvas_save_projection(after) == canvas_save_projection(before)
    assert canvas_save_projection(before) == canvas_save_projection(after)


def test_every_dropped_field_together_leaves_the_projection_equal():
    after = _apply(_all_dropped)
    assert canvas_save_projection(after) == canvas_save_projection(_canvas())


@pytest.mark.parametrize(("label", "edit"), KEPT, ids=[label for label, _ in KEPT])
def test_a_kept_field_alone_makes_the_projection_differ(label, edit):
    assert canvas_save_projection(_apply(edit)) != canvas_save_projection(_canvas())


@pytest.mark.parametrize(("label", "edit"), KEPT, ids=[label for label, _ in KEPT])
def test_a_kept_field_with_every_dropped_field_still_differs(label, edit):
    assert canvas_save_projection(_apply(_all_dropped, edit)) != canvas_save_projection(_canvas())


@pytest.mark.parametrize(("label", "dropped"), DROPPED, ids=[label for label, _ in DROPPED])
def test_each_dropped_field_with_a_real_change_still_differs(label, dropped):
    for _, kept in KEPT:
        assert canvas_save_projection(_apply(dropped, kept)) != canvas_save_projection(_canvas())


def test_key_order_does_not_count():
    before = _canvas()
    after = copy.deepcopy(before)
    after["nodes"][0] = dict(reversed(list(after["nodes"][0].items())))
    after["nodes"][0]["data"] = dict(reversed(list(after["nodes"][0]["data"].items())))
    after["edges"][0]["data"] = dict(reversed(list(after["edges"][0]["data"].items())))
    after = dict(reversed(list(after.items())))
    assert canvas_save_projection(after) == canvas_save_projection(before)


def test_drops_exactly_the_listed_fields_and_keeps_the_rest():
    projected = canvas_save_projection(_canvas())
    assert set(projected) == {"nodes", "edges"}
    n1 = projected["nodes"][0]
    assert n1 == {
        "id": "n1",
        "position": {"x": 0, "y": 0},
        "data": {
            "device": {"id": DEV_A},
            "l3": {"routes": [{"destination": "10.0.0.0/24", "interface": "eth1"}]},
        },
    }
    assert projected["nodes"][2] == _canvas()["nodes"][2]
    e1 = projected["edges"][0]
    assert e1["data"] == {
        "layer": "L1",
        "sourcePort": "p-a1",
        "targetPort": "p-b1",
        "source_port_name": "eth1",
        "target_port_name": "eth2",
        "portsCabled": True,
    }
    assert {k for k in e1 if k != "data"} == {
        "id",
        "source",
        "target",
        "type",
        "sourceHandle",
        "targetHandle",
    }


def test_load_derived_device_keys_are_the_allowlist_but_id_and_role():
    """The device keys a save sends that inventory, not the user, decides; `id`
    names the device and `role` is a template placeholder, so both stay compared."""
    assert LOAD_DERIVED_DEVICE_KEYS == DEVICE_NODE_ALLOWED_KEYS - {"id", "role"}
    assert LOAD_DERIVED_DEVICE_NODE_TYPE == "deviceNode"
    assert EDITOR_VIEW_CANVAS_KEYS == {"selectedEdgeLayer", "viewport"}


# A node the load does not hydrate (no device id, an empty or non-string one, or a
# network element carrying a stray data.device) keeps every field: the load writes
# nothing on it, so a difference there is the writer's own.
def _unhydrated(device: object, node_type: object = "deviceNode") -> dict:
    node: dict = {
        "id": "u",
        "position": {"x": 0, "y": 0},
        "data": {"device": device, "label": "slot", "topologyType": "PHYSICAL"},
    }
    if node_type is not None:
        node["type"] = node_type
    return {"nodes": [node], "edges": []}


UNHYDRATED = [
    ("no device id", {"name": "slot", "status": "AVAILABLE"}, "deviceNode"),
    ("an empty device id", {"id": "", "name": "slot", "status": "AVAILABLE"}, "deviceNode"),
    ("a non-string device id", {"id": 7, "name": "slot", "status": "AVAILABLE"}, "deviceNode"),
    (
        "an element with a stray device",
        {"id": DEV_A, "name": "slot", "status": "AVAILABLE"},
        "networkElementNode",
    ),
]


@pytest.mark.parametrize(
    ("label", "device", "node_type"), UNHYDRATED, ids=[label for label, _, _ in UNHYDRATED]
)
@pytest.mark.parametrize(
    "where",
    ["device name", "device status", "data label", "data topologyType", "type"],
)
def test_a_node_the_load_does_not_hydrate_keeps_every_field(label, device, node_type, where):
    before = _unhydrated(dict(device), node_type)
    after = copy.deepcopy(before)
    node = after["nodes"][0]
    if where == "device name":
        node["data"]["device"]["name"] = "other"
    elif where == "device status":
        node["data"]["device"]["status"] = "RESERVED"
    elif where == "data label":
        node["data"]["label"] = "other"
    elif where == "data topologyType":
        node["data"]["topologyType"] = "CLOUD"
    else:
        node["type"] = "deviceNode" if node_type != "deviceNode" else None
    assert canvas_save_projection(after) != canvas_save_projection(before)


def test_a_device_node_with_no_type_is_hydrated_and_compares_equal_to_a_typed_one():
    """The one-time case: a stored device node with no `type`, which the load
    types `deviceNode`."""
    untyped = _canvas()
    del _node(untyped, "n1")["type"]
    assert canvas_save_projection(untyped) == canvas_save_projection(_canvas())


@pytest.mark.parametrize(
    "canvas",
    [
        None,
        [],
        "text",
        {},
        {"nodes": None, "edges": None},
        {"nodes": "x", "edges": 3},
        {"nodes": [None, 1, "n", {"id": "a", "data": None}, {"id": "b", "data": {"device": "d"}}]},
        {"edges": [None, {"id": "e", "data": "x"}, {"id": "f", "data": None}]},
    ],
    ids=[
        "none",
        "a list",
        "a string",
        "empty",
        "null lists",
        "non-list nodes and edges",
        "odd nodes",
        "odd edges",
    ],
)
def test_a_canvas_of_any_shape_projects_without_raising_and_is_kept(canvas):
    before = copy.deepcopy(canvas)
    projected = canvas_save_projection(canvas)
    assert canvas == before
    assert canvas_save_projection(projected) == projected
    if not isinstance(canvas, dict):
        assert projected is canvas
    else:
        # Nothing in these canvases is a dropped field.
        assert projected == canvas


def test_does_not_mutate_input():
    canvas = _apply(_set(_n1, "measured", {"width": 1}), _set(_top, "viewport", {"zoom": 1}))
    before = copy.deepcopy(canvas)
    canvas_save_projection(canvas)
    assert canvas == before


def test_idempotent():
    once = canvas_save_projection(_apply(_all_dropped))
    assert canvas_save_projection(once) == once
