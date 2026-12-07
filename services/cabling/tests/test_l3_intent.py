"""Unit tests for the L3 routing-intent canvas parser (ADR 0014 phase 1, issue #34)."""

import ipaddress
import json
import uuid

import pytest
from app.models.fork import ForkL3Route
from app.services.l3_intent import (
    ZONE_ID_REFUSAL,
    L3IntentMalformed,
    RouteSpec,
    _parse_node_l3_full,
    canvas_has_l3,
    merge_candidates_by_device,
    parse_l3_intent,
    parse_l3_intent_tolerant,
    parse_node_l3,
    route_limit_message,
    walk_l3_nodes,
)
from herd_common.column_text import column_length
from herd_common.l3_route_limit import MAX_ROUTES_PER_SWITCH

DEVICE_A = uuid.uuid4()
DEVICE_B = uuid.uuid4()


def _canvas(nodes: list[dict]) -> dict:
    return {"nodes": nodes, "edges": []}


def _switch_node(node_id: str, device_id: uuid.UUID, l3: dict | None = None) -> dict:
    data: dict = {"device": {"id": str(device_id)}}
    if l3 is not None:
        data["l3"] = l3
    return {"id": node_id, "data": data}


def _element_node(node_id: str, l3: dict | None = None) -> dict:
    data: dict = {"element": {"id": "elem-1"}}
    if l3 is not None:
        data["l3"] = l3
    return {"id": node_id, "type": "networkElementNode", "data": data}


# --- RouteSpec.route_key ---


def test_route_key_packs_all_four_fields_as_json():
    """S4 review fix, round 2: route_key JSON-packs all four fields, including
    virtual_router, since the driver contract carries no VRF but the identity
    must still distinguish two routes that differ only by it."""
    spec = RouteSpec(
        destination="10.20.0.0/24", next_hop="10.0.0.2", interface="eth1", virtual_router=None
    )
    assert spec.route_key == json.dumps(["10.20.0.0/24", "eth1", "10.0.0.2", ""])


def test_route_key_empty_string_for_null_next_hop_and_virtual_router():
    spec = RouteSpec(
        destination="10.20.0.0/24", next_hop=None, interface="eth1", virtual_router=None
    )
    assert spec.route_key == json.dumps(["10.20.0.0/24", "eth1", "", ""])


def test_route_key_worst_case_field_widths_round_trip():
    """#758: the four fields at their 64-char cap, chosen to stress JSON packing
    (non-ASCII, all double quotes, all backslashes, a mixed field combining all
    three plus plain ASCII) round-trip through a real parse. No assertion here
    pins a byte length to 400 or any other fixed bound: the column is now
    ``Text`` precisely so width is not the limiting factor; this test only pins
    that packing and re-parsing is lossless and reports the measured length for
    visibility.
    """
    destination = "é" * 64  # non-ASCII; not a parseable IP network, kept verbatim
    interface = '"' * 64
    next_hop = "\\" * 64
    virtual_router = ('a"b\\' + "é") * 12 + "abcd"  # mixed, exactly 64 chars
    assert len(virtual_router) == 64

    node = _switch_node(
        "n1",
        DEVICE_A,
        {
            "routes": [
                {
                    "destination": destination,
                    "interface": interface,
                    "next_hop": next_hop,
                    "virtual_router": virtual_router,
                }
            ]
        },
    )
    result = parse_l3_intent(_canvas([node]))
    [spec] = result[DEVICE_A]
    assert spec.destination == destination
    assert spec.interface == interface
    assert spec.next_hop == next_hop
    assert spec.virtual_router == virtual_router

    key = spec.route_key
    # ensure_ascii=False (#758 fix): non-ASCII characters are stored as UTF-8,
    # not \\uXXXX-escaped, so they must appear literally in the packed key.
    assert destination in key
    assert json.loads(key) == [destination, interface, next_hop, virtual_router]

    # Reported for visibility only; nothing here asserts a fixed bound.
    measured_length = len(key.encode("utf-8"))
    assert measured_length > 0


# --- parse_node_l3 / parse_l3_intent: valid shapes ---


def test_parse_valid_single_route():
    l3 = {"routes": [{"destination": "10.20.0.0/24", "next_hop": "10.0.0.2", "interface": "eth1"}]}
    routes = parse_node_l3("n1", l3)
    assert routes == [
        RouteSpec(
            destination="10.20.0.0/24",
            next_hop="10.0.0.2",
            interface="eth1",
            virtual_router=None,
            source_index=0,
        )
    ]


def test_parse_valid_interface_route_no_next_hop():
    l3 = {"routes": [{"destination": "0.0.0.0/0", "interface": "eth0"}]}
    routes = parse_node_l3("n1", l3)
    assert routes[0].next_hop is None


def test_parse_valid_with_virtual_router():
    l3 = {
        "routes": [
            {
                "destination": "10.20.0.0/24",
                "next_hop": "10.0.0.2",
                "interface": "eth1",
                "virtual_router": "default",
            }
        ]
    }
    routes = parse_node_l3("n1", l3)
    assert routes[0].virtual_router == "default"


def test_parse_empty_routes_list_is_valid():
    assert parse_node_l3("n1", {"routes": []}) == []


def test_parse_l3_intent_whole_canvas():
    canvas = _canvas(
        [
            _switch_node(
                "n1",
                DEVICE_A,
                {"routes": [{"destination": "10.0.0.0/24", "interface": "eth0"}]},
            ),
            _switch_node("n2", DEVICE_B),  # no l3 key: absent from the result
        ]
    )
    result = parse_l3_intent(canvas)
    assert set(result.keys()) == {DEVICE_A}
    assert len(result[DEVICE_A]) == 1


def test_parse_l3_intent_none_canvas_returns_empty():
    assert parse_l3_intent(None) == {}


def test_parse_l3_intent_no_nodes_key_returns_empty():
    assert parse_l3_intent({}) == {}


# --- Duplicate collapse ---


def test_duplicate_route_key_collapses_to_first_occurrence():
    l3 = {
        "routes": [
            {"destination": "10.0.0.0/24", "interface": "eth0", "next_hop": "10.0.0.1"},
            {"destination": "10.0.0.0/24", "interface": "eth0", "next_hop": "10.0.0.1"},
        ]
    }
    routes = parse_node_l3("n1", l3)
    assert len(routes) == 1


def test_routes_differing_only_by_virtual_router_are_distinct_not_deduped():
    """S4 review fix, round 2: virtual_router is part of route_key's identity
    now, so two routes sharing destination/interface/next_hop but differing by
    virtual_router are DISTINCT rows, not a duplicate collapse."""
    l3 = {
        "routes": [
            {"destination": "10.0.0.0/24", "interface": "eth0"},
            {"destination": "10.0.0.0/24", "interface": "eth0", "virtual_router": "vr2"},
        ]
    }
    routes = parse_node_l3("n1", l3)
    assert len(routes) == 2
    assert {r.virtual_router for r in routes} == {None, "vr2"}


def test_duplicate_route_key_keeps_first_when_all_four_fields_match():
    # A genuine duplicate (identical on all four identity fields, virtual_router
    # included): the first occurrence wins.
    l3 = {
        "routes": [
            {"destination": "10.0.0.0/24", "interface": "eth0", "virtual_router": "vr1"},
            {
                "destination": "10.0.0.0/24",
                "interface": "eth0",
                "next_hop": None,
                "virtual_router": "vr1",
            },
        ]
    }
    routes = parse_node_l3("n1", l3)
    assert len(routes) == 1
    assert routes[0].virtual_router == "vr1"


# --- Nodes without l3 / element nodes ignored ---


def test_node_without_l3_key_is_absent_from_result():
    canvas = _canvas([_switch_node("n1", DEVICE_A)])
    assert parse_l3_intent(canvas) == {}


def test_element_node_l3_is_never_read():
    """An element node never resolves through node_to_device_map, so a stray l3
    key on one (malformed usage) is silently never parsed, not even to raise."""
    canvas = _canvas([_element_node("e1", {"routes": "not-a-list-but-never-read"})])
    assert parse_l3_intent(canvas) == {}


def test_node_with_no_device_id_is_skipped():
    canvas = _canvas([{"id": "n1", "data": {"l3": {"routes": []}}}])
    assert parse_l3_intent(canvas) == {}


# --- Malformed shapes ---


def test_malformed_l3_not_an_object():
    with pytest.raises(L3IntentMalformed) as exc:
        parse_node_l3("n1", ["not", "a", "dict"])
    assert exc.value.node_id == "n1"


def test_malformed_l3_extra_top_level_key():
    with pytest.raises(L3IntentMalformed):
        parse_node_l3("n1", {"routes": [], "extra": 1})


def test_malformed_l3_missing_routes_key():
    with pytest.raises(L3IntentMalformed):
        parse_node_l3("n1", {})


def test_malformed_routes_not_a_list():
    with pytest.raises(L3IntentMalformed):
        parse_node_l3("n1", {"routes": "not-a-list"})


def test_malformed_route_item_not_an_object():
    with pytest.raises(L3IntentMalformed):
        parse_node_l3("n1", {"routes": ["not-a-dict"]})


def test_malformed_route_unexpected_key():
    with pytest.raises(L3IntentMalformed):
        parse_node_l3(
            "n1",
            {"routes": [{"destination": "10.0.0.0/24", "interface": "eth0", "bogus": "x"}]},
        )


def test_malformed_route_missing_destination():
    with pytest.raises(L3IntentMalformed):
        parse_node_l3("n1", {"routes": [{"interface": "eth0"}]})


def test_malformed_route_missing_interface():
    with pytest.raises(L3IntentMalformed):
        parse_node_l3("n1", {"routes": [{"destination": "10.0.0.0/24"}]})


def test_malformed_route_empty_destination():
    with pytest.raises(L3IntentMalformed):
        parse_node_l3("n1", {"routes": [{"destination": "", "interface": "eth0"}]})


def test_malformed_route_destination_too_long():
    with pytest.raises(L3IntentMalformed):
        parse_node_l3("n1", {"routes": [{"destination": "x" * 65, "interface": "eth0"}]})


@pytest.mark.parametrize("field", ["destination", "interface", "next_hop", "virtual_router"])
def test_malformed_route_field_holding_a_nul(field):
    route = {"destination": "10.0.0.0/24", "interface": "eth0", field: "eth\x000"}
    with pytest.raises(L3IntentMalformed) as exc:
        parse_node_l3("n1", {"routes": [route]})
    assert exc.value.message == f"'{field}' must not hold a NUL character"


def test_malformed_route_interface_wrong_type():
    with pytest.raises(L3IntentMalformed):
        parse_node_l3("n1", {"routes": [{"destination": "10.0.0.0/24", "interface": 5}]})


def test_malformed_route_next_hop_too_long():
    with pytest.raises(L3IntentMalformed):
        parse_node_l3(
            "n1",
            {"routes": [{"destination": "10.0.0.0/24", "interface": "eth0", "next_hop": "x" * 65}]},
        )


def test_malformed_route_virtual_router_wrong_type():
    with pytest.raises(L3IntentMalformed):
        parse_node_l3(
            "n1",
            {"routes": [{"destination": "10.0.0.0/24", "interface": "eth0", "virtual_router": 5}]},
        )


def test_malformed_route_next_hop_null_is_allowed():
    routes = parse_node_l3(
        "n1", {"routes": [{"destination": "10.0.0.0/24", "interface": "eth0", "next_hop": None}]}
    )
    assert routes[0].next_hop is None


def test_parse_l3_intent_raises_on_first_malformed_node_in_canvas_order():
    canvas = _canvas(
        [
            _switch_node("n1", DEVICE_A, {"routes": []}),
            _switch_node("n2", DEVICE_B, {"bad": "shape"}),
        ]
    )
    with pytest.raises(L3IntentMalformed) as exc:
        parse_l3_intent(canvas)
    assert exc.value.node_id == "n2"


# --- R10: empty routes list is no intent at all ---


def test_parse_l3_intent_empty_routes_list_is_absent_not_empty_list():
    canvas = _canvas([_switch_node("n1", DEVICE_A, {"routes": []})])
    assert parse_l3_intent(canvas) == {}


def test_parse_l3_intent_one_empty_one_nonempty_node():
    canvas = _canvas(
        [
            _switch_node("n1", DEVICE_A, {"routes": []}),
            _switch_node(
                "n2", DEVICE_B, {"routes": [{"destination": "10.0.0.0/24", "interface": "eth0"}]}
            ),
        ]
    )
    result = parse_l3_intent(canvas)
    assert set(result.keys()) == {DEVICE_B}


# --- R5(a): two nodes resolving to one device merge their routes ---


def test_parse_l3_intent_merges_routes_across_two_nodes_same_device():
    canvas = _canvas(
        [
            _switch_node(
                "n1", DEVICE_A, {"routes": [{"destination": "10.0.0.0/24", "interface": "eth0"}]}
            ),
            _switch_node(
                "n2", DEVICE_A, {"routes": [{"destination": "10.1.0.0/24", "interface": "eth1"}]}
            ),
        ]
    )
    result = parse_l3_intent(canvas)
    assert set(result.keys()) == {DEVICE_A}
    assert {r.route_key for r in result[DEVICE_A]} == {
        json.dumps(["10.0.0.0/24", "eth0", "", ""]),
        json.dumps(["10.1.0.0/24", "eth1", "", ""]),
    }


def test_parse_l3_intent_merge_keeps_both_when_virtual_router_differs():
    """S4 review fix, round 2: virtual_router is part of the identity, so two
    nodes' routes that differ only by virtual_router merge into TWO distinct
    rows for the device, not a one-wins collapse."""
    canvas = _canvas(
        [
            _switch_node(
                "n1",
                DEVICE_A,
                {
                    "routes": [
                        {"destination": "10.0.0.0/24", "interface": "eth0", "virtual_router": "vr1"}
                    ]
                },
            ),
            _switch_node(
                "n2",
                DEVICE_A,
                {
                    "routes": [
                        {"destination": "10.0.0.0/24", "interface": "eth0", "virtual_router": "vr2"}
                    ]
                },
            ),
        ]
    )
    result = parse_l3_intent(canvas)
    assert len(result[DEVICE_A]) == 2
    assert {r.virtual_router for r in result[DEVICE_A]} == {"vr1", "vr2"}


def test_parse_l3_intent_merge_dedupes_on_full_identity_first_wins():
    """A genuine duplicate across two nodes (identical on all four identity
    fields) still collapses to the first occurrence."""
    canvas = _canvas(
        [
            _switch_node(
                "n1",
                DEVICE_A,
                {
                    "routes": [
                        {"destination": "10.0.0.0/24", "interface": "eth0", "virtual_router": "vr1"}
                    ]
                },
            ),
            _switch_node(
                "n2",
                DEVICE_A,
                {
                    "routes": [
                        {"destination": "10.0.0.0/24", "interface": "eth0", "virtual_router": "vr1"}
                    ]
                },
            ),
        ]
    )
    result = parse_l3_intent(canvas)
    assert len(result[DEVICE_A]) == 1
    assert result[DEVICE_A][0].virtual_router == "vr1"


# --- R5(b): "" normalizes to null for optional fields ---


def test_next_hop_empty_string_normalizes_to_null():
    routes = parse_node_l3(
        "n1", {"routes": [{"destination": "10.0.0.0/24", "interface": "eth0", "next_hop": ""}]}
    )
    assert routes[0].next_hop is None


def test_virtual_router_empty_string_normalizes_to_null():
    routes = parse_node_l3(
        "n1",
        {"routes": [{"destination": "10.0.0.0/24", "interface": "eth0", "virtual_router": ""}]},
    )
    assert routes[0].virtual_router is None


# --- R5(c): destination canonicalization ---


def test_destination_canonicalized_when_parseable():
    routes = parse_node_l3("n1", {"routes": [{"destination": "10.0.0.5/24", "interface": "eth0"}]})
    assert routes[0].destination == "10.0.0.0/24"


def test_destination_kept_verbatim_when_not_parseable():
    routes = parse_node_l3("n1", {"routes": [{"destination": "not-an-ip", "interface": "eth0"}]})
    assert routes[0].destination == "not-an-ip"


# --- a destination is stored as parsed, so it must fit its column (issue #1803) ---

_DESTINATION_WIDTH = column_length(ForkL3Route.destination)
# A zone id at the field's 64-character limit; its canonical network kept the zone and
# appended `/128`, 68 characters.
_ZONE_AT_THE_LIMIT = "fe80::1%" + "a" * 56


@pytest.mark.parametrize(
    "destination",
    ["fe80::1%eth0", "fe80::1%1/64", "fe80::%a", _ZONE_AT_THE_LIMIT, "not-an-ip%x"],
    ids=["named-zone", "numbered-zone-with-prefix", "one-character-zone", "at-the-limit", "text"],
)
def test_a_destination_holding_a_zone_id_is_malformed(destination):
    assert len(destination) <= 64
    with pytest.raises(L3IntentMalformed) as exc:
        parse_node_l3("n1", {"routes": [{"destination": destination, "interface": "eth0"}]})
    assert (
        exc.value.message == ZONE_ID_REFUSAL == "'destination' must not hold an IPv6 zone id ('%')"
    )


def test_a_zone_id_canonical_form_was_longer_than_the_column():
    """Why the zone id is refused rather than canonicalized: the form the parser wrote
    before issue #1803 does not fit `fork_l3_routes.destination`."""
    assert len(_ZONE_AT_THE_LIMIT) == 64
    assert (
        len(str(ipaddress.ip_network(_ZONE_AT_THE_LIMIT, strict=False)))
        == 68
        > (_DESTINATION_WIDTH)
    )


@pytest.mark.parametrize(
    ("destination", "canonical"),
    [
        ("ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", "ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff/128"),
        ("255.255.255.255", "255.255.255.255/32"),
        ("x" * 64, "x" * 64),
    ],
    ids=["longest-ipv6", "longest-ipv4", "unparseable-at-the-limit"],
)
def test_every_destination_the_parser_passes_fits_its_column(destination, canonical):
    """Without a zone id the canonical form is at most 43 characters, and an
    unparseable destination is kept as written, at most 64."""
    routes = parse_node_l3("n1", {"routes": [{"destination": destination, "interface": "eth0"}]})
    assert routes[0].destination == canonical
    assert len(canonical) <= _DESTINATION_WIDTH


def test_a_zone_id_destination_is_malformed_in_every_parse_path(caplog):
    zoned = _switch_node(
        "n1", DEVICE_A, {"routes": [{"destination": "fe80::1%eth0", "interface": "eth0"}]}
    )
    plain = _switch_node(
        "n2", DEVICE_B, {"routes": [{"destination": "10.0.0.0/24", "interface": "eth0"}]}
    )
    canvas = _canvas([zoned, plain])
    with pytest.raises(L3IntentMalformed) as exc:
        parse_l3_intent(canvas)
    assert (exc.value.node_id, exc.value.message) == ("n1", ZONE_ID_REFUSAL)
    with caplog.at_level("WARNING", logger="app.services.l3_intent"):
        assert set(parse_l3_intent_tolerant(canvas)) == {DEVICE_B}
    assert any("n1" in record.getMessage() for record in caplog.records)
    _candidates, malformed = walk_l3_nodes(canvas)
    assert [(node, device, exc.message) for node, device, exc in malformed] == [
        ("n1", DEVICE_A, ZONE_ID_REFUSAL)
    ]


# --- S4: route_key includes virtual_router (JSON-packed, no separator ban) ---


def test_route_key_distinguishes_by_virtual_router():
    a = RouteSpec(destination="10.0.0.0/24", next_hop=None, interface="eth0", virtual_router="vr1")
    b = RouteSpec(destination="10.0.0.0/24", next_hop=None, interface="eth0", virtual_router="vr2")
    assert a.route_key != b.route_key


def test_route_key_same_when_virtual_router_matches():
    a = RouteSpec(destination="10.0.0.0/24", next_hop=None, interface="eth0", virtual_router="vr1")
    b = RouteSpec(destination="10.0.0.0/24", next_hop=None, interface="eth0", virtual_router="vr1")
    assert a.route_key == b.route_key


def test_pipe_in_fields_no_longer_malformed():
    """S4 review fix, round 2: route_key is JSON-packed, so a literal '|' (the
    old separator) is an ordinary character again, not a malformed-shape trigger."""
    routes = parse_node_l3(
        "n1", {"routes": [{"destination": "10.0.0.0/24", "interface": "eth0|1"}]}
    )
    assert routes[0].interface == "eth0|1"


def test_two_routes_differing_only_by_virtual_router_both_persist_in_one_node():
    routes = parse_node_l3(
        "n1",
        {
            "routes": [
                {"destination": "10.0.0.0/24", "interface": "eth0", "virtual_router": "vr1"},
                {"destination": "10.0.0.0/24", "interface": "eth0", "virtual_router": "vr2"},
            ]
        },
    )
    assert len(routes) == 2
    assert {r.virtual_router for r in routes} == {"vr1", "vr2"}


# --- canvas_has_l3 ---


def test_canvas_has_l3_true_when_any_node_carries_l3():
    canvas = _canvas([_switch_node("n1", DEVICE_A, {"routes": []})])
    assert canvas_has_l3(canvas) is True


def test_canvas_has_l3_false_when_no_node_carries_l3():
    canvas = _canvas([_switch_node("n1", DEVICE_A)])
    assert canvas_has_l3(canvas) is False


# --- parse_l3_intent_tolerant (R4): drops malformed nodes, keeps well-formed ones ---


def test_parse_l3_intent_tolerant_drops_malformed_node_keeps_others():
    canvas = _canvas(
        [
            _switch_node("n1", DEVICE_A, {"bad": "shape"}),
            _switch_node(
                "n2", DEVICE_B, {"routes": [{"destination": "10.0.0.0/24", "interface": "eth0"}]}
            ),
        ]
    )
    result = parse_l3_intent_tolerant(canvas)
    assert set(result.keys()) == {DEVICE_B}


def test_parse_l3_intent_tolerant_logs_warning_naming_the_node(caplog):
    canvas = _canvas([_switch_node("n1", DEVICE_A, {"bad": "shape"})])
    with caplog.at_level("WARNING", logger="app.services.l3_intent"):
        result = parse_l3_intent_tolerant(canvas)
    assert result == {}
    assert any("n1" in record.getMessage() for record in caplog.records)


def test_parse_l3_intent_tolerant_all_malformed_returns_empty():
    canvas = _canvas([_switch_node("n1", DEVICE_A, {"bad": "shape"})])
    assert parse_l3_intent_tolerant(canvas) == {}


def test_parse_l3_intent_tolerant_never_raises():
    canvas = _canvas(
        [
            _switch_node("n1", DEVICE_A, ["not", "a", "dict"]),
            _switch_node("n2", DEVICE_B, {"routes": "not-a-list"}),
        ]
    )
    # Must not raise, unlike parse_l3_intent on the same canvas.
    assert parse_l3_intent_tolerant(canvas) == {}
    with pytest.raises(L3IntentMalformed):
        parse_l3_intent(canvas)


# --- S12: source_index survives a collapse; duplicate indices are reported ---


def test_source_index_is_original_position_not_post_collapse():
    """A route after a collapsed duplicate keeps its ORIGINAL list position,
    not the position it ends up at after the duplicate is dropped."""
    l3 = {
        "routes": [
            {"destination": "10.0.0.0/24", "interface": "eth0"},  # index 0, kept
            {"destination": "10.0.0.0/24", "interface": "eth0"},  # index 1, duplicate, dropped
            {"destination": "10.1.0.0/24", "interface": "eth1"},  # index 2, kept
        ]
    }
    routes, duplicate_indices = _parse_node_l3_full("n1", l3)
    assert [r.source_index for r in routes] == [0, 2]
    assert duplicate_indices == [1]


def test_parse_node_l3_full_no_duplicates_returns_empty_list():
    l3 = {"routes": [{"destination": "10.0.0.0/24", "interface": "eth0"}]}
    routes, duplicate_indices = _parse_node_l3_full("n1", l3)
    assert duplicate_indices == []
    assert routes[0].source_index == 0


def test_parse_node_l3_discards_duplicate_indices():
    """The public parse_node_l3 still returns just the deduped routes."""
    l3 = {
        "routes": [
            {"destination": "10.0.0.0/24", "interface": "eth0"},
            {"destination": "10.0.0.0/24", "interface": "eth0"},
        ]
    }
    routes = parse_node_l3("n1", l3)
    assert len(routes) == 1


# --- walk_l3_nodes (S10): the one shared per-node canvas walk ---


def test_walk_l3_nodes_returns_candidates_and_malformed_separately():
    canvas = _canvas(
        [
            _switch_node(
                "n1", DEVICE_A, {"routes": [{"destination": "10.0.0.0/24", "interface": "eth0"}]}
            ),
            _switch_node("n2", DEVICE_B, {"bad": "shape"}),
        ]
    )
    candidates, malformed = walk_l3_nodes(canvas)
    assert [c[0] for c in candidates] == ["n1"]
    assert [m[0] for m in malformed] == ["n2"]
    assert malformed[0][1] == DEVICE_B


def test_walk_l3_nodes_empty_routes_list_absent_from_candidates():
    canvas = _canvas([_switch_node("n1", DEVICE_A, {"routes": []})])
    candidates, malformed = walk_l3_nodes(canvas)
    assert candidates == []
    assert malformed == []


def test_walk_l3_nodes_carries_duplicate_indices_per_node():
    canvas = _canvas(
        [
            _switch_node(
                "n1",
                DEVICE_A,
                {
                    "routes": [
                        {"destination": "10.0.0.0/24", "interface": "eth0"},
                        {"destination": "10.0.0.0/24", "interface": "eth0"},
                    ]
                },
            ),
        ]
    )
    candidates, _malformed = walk_l3_nodes(canvas)
    assert len(candidates) == 1
    _node_id, _device_id, routes, duplicate_indices = candidates[0]
    assert len(routes) == 1
    assert duplicate_indices == [1]


def test_merge_candidates_by_device_matches_parse_l3_intent():
    canvas = _canvas(
        [
            _switch_node(
                "n1", DEVICE_A, {"routes": [{"destination": "10.0.0.0/24", "interface": "eth0"}]}
            ),
            _switch_node(
                "n2", DEVICE_A, {"routes": [{"destination": "10.1.0.0/24", "interface": "eth1"}]}
            ),
        ]
    )
    candidates, _malformed = walk_l3_nodes(canvas)
    merged = merge_candidates_by_device(candidates)
    assert merged == parse_l3_intent(canvas)


# --- issue #1493: the per-switch route limit --------------------------------


def _routes(start: int, count: int) -> list[dict]:
    """`count` distinct routes, numbered from `start` (distinct across calls whose
    ranges do not overlap)."""
    return [
        {"destination": f"10.{i // 256}.{i % 256}.0/24", "interface": "eth0"}
        for i in range(start, start + count)
    ]


def test_a_switch_at_the_route_limit_parses():
    canvas = _canvas([_switch_node("n1", DEVICE_A, {"routes": _routes(0, MAX_ROUTES_PER_SWITCH)})])
    candidates, malformed = walk_l3_nodes(canvas)
    assert malformed == []
    assert len(candidates[0][2]) == MAX_ROUTES_PER_SWITCH
    assert len(parse_l3_intent(canvas)[DEVICE_A]) == MAX_ROUTES_PER_SWITCH


def test_a_switch_one_route_over_the_limit_is_malformed_with_the_exact_message():
    over = MAX_ROUTES_PER_SWITCH + 1
    canvas = _canvas([_switch_node("n1", DEVICE_A, {"routes": _routes(0, over)})])
    candidates, malformed = walk_l3_nodes(canvas)
    assert candidates == []
    [(node_id, device_id, exc)] = malformed
    assert (node_id, device_id, exc.node_id) == ("n1", DEVICE_A, "n1")
    assert exc.message == (
        f"switch {DEVICE_A} has 1001 distinct routes; a switch carries at most 1000"
    )
    assert exc.message == route_limit_message(DEVICE_A, over)
    with pytest.raises(L3IntentMalformed) as raised:
        parse_l3_intent(canvas)
    assert raised.value.message == exc.message


def test_duplicates_do_not_count_against_the_route_limit():
    """1,000 distinct routes plus a copy of every one of them, and one more route
    spelled differently but of the same identity, is still exactly the limit."""
    routes = _routes(0, MAX_ROUTES_PER_SWITCH)
    same_identity = {"destination": "10.0.0.9/24", "interface": "eth0", "next_hop": ""}
    canvas = _canvas([_switch_node("n1", DEVICE_A, {"routes": routes + routes + [same_identity]})])
    candidates, malformed = walk_l3_nodes(canvas)
    assert malformed == []
    _node_id, _device_id, parsed, duplicate_indices = candidates[0]
    assert len(parsed) == MAX_ROUTES_PER_SWITCH
    assert len(duplicate_indices) == MAX_ROUTES_PER_SWITCH + 1


def test_the_route_limit_counts_a_switch_merged_across_its_nodes():
    """Two nodes of one switch, each under the limit, whose merged distinct set is one
    over: both nodes are malformed with the switch-wide count, in canvas order, and a
    switch in between is unaffected."""
    canvas = _canvas(
        [
            _switch_node("n1", DEVICE_A, {"routes": _routes(0, 600)}),
            _switch_node("n2", DEVICE_B, {"routes": _routes(0, 3)}),
            _switch_node("n3", DEVICE_A, {"routes": _routes(600, 401)}),
        ]
    )
    candidates, malformed = walk_l3_nodes(canvas)
    assert [(c[0], c[1]) for c in candidates] == [("n2", DEVICE_B)]
    assert [(node_id, device_id) for node_id, device_id, _ in malformed] == [
        ("n1", DEVICE_A),
        ("n3", DEVICE_A),
    ]
    assert {exc.message for _n, _d, exc in malformed} == {route_limit_message(DEVICE_A, 1001)}
    with pytest.raises(L3IntentMalformed) as raised:
        parse_l3_intent(canvas)
    assert raised.value.node_id == "n1"


def test_routes_two_nodes_of_one_switch_share_count_once_toward_the_limit():
    """600 plus 600 routes sharing 200 identities merge to exactly 1,000: allowed."""
    canvas = _canvas(
        [
            _switch_node("n1", DEVICE_A, {"routes": _routes(0, 600)}),
            _switch_node("n2", DEVICE_A, {"routes": _routes(400, 600)}),
        ]
    )
    candidates, malformed = walk_l3_nodes(canvas)
    assert malformed == []
    assert len(parse_l3_intent(canvas)[DEVICE_A]) == MAX_ROUTES_PER_SWITCH


def test_a_shape_malformed_node_after_an_over_limit_switch_keeps_canvas_order():
    """The limit's malformed entries interleave with shape refusals in canvas node
    order, so the strict parser still raises on the FIRST refused node."""
    canvas = _canvas(
        [
            _switch_node("n1", DEVICE_B, {"bad": "shape"}),
            _switch_node("n2", DEVICE_A, {"routes": _routes(0, MAX_ROUTES_PER_SWITCH + 1)}),
            _switch_node("n3", DEVICE_B, {"routes": "not-a-list"}),
        ]
    )
    _candidates, malformed = walk_l3_nodes(canvas)
    assert [node_id for node_id, _d, _e in malformed] == ["n1", "n2", "n3"]


def test_the_tolerant_parser_drops_an_over_limit_switch_and_keeps_the_others(caplog):
    canvas = _canvas(
        [
            _switch_node("n1", DEVICE_A, {"routes": _routes(0, MAX_ROUTES_PER_SWITCH + 1)}),
            _switch_node("n2", DEVICE_B, {"routes": _routes(0, 2)}),
        ]
    )
    with caplog.at_level("WARNING", logger="app.services.l3_intent"):
        result = parse_l3_intent_tolerant(canvas)
    assert set(result) == {DEVICE_B}
    assert any("n1" in r.getMessage() and "1001" in r.getMessage() for r in caplog.records)
