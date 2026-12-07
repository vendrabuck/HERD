"""Canvas parser for Layer 3 routing intent (ADR 0014 phase 1, issue #34).

A device node whose device is a `Layer 3 Switch` may carry `data.l3 = {"routes":
[...]}` in canvas_data (ADR 0014 Decision 1). This module is the single place that
reads that shape off a canvas and turns it into ``RouteSpec`` objects; nothing else
in cabling parses ``data.l3`` directly. Imports from ``canvas_nodes`` only (R1
review fix on 2ade362c): there is no cycle to work around here.

``route_key`` is the route identity used both by the fork-save set reconcile
(``fork_save_service.save_fork``, ``fork_service.create_fork``) and by the
``fork_l3_routes`` unique constraint. S4 review fix (round 2 on 2ade362c): it now
packs all FOUR fields, including ``virtual_router``. The packing itself moved to
``herd_common.l3_route_identity.route_identity_key`` (issue #757, ADR 0014
addendum X-E): ``route_key`` just calls it, so the identity formula lives in
exactly one place shared with execution, which uses the same helper wherever a
fork route is compared to a pinned route or a ledger row (ADR 0014 phase 3). The
driver contract carries no VRF concept, so the actual driver call arguments stay
three fields (destination, next_hop, interface); only the IDENTITY used for
comparison and storage is four fields. JSON's own escaping makes any field value
safe to pack, so R5(d)'s ``|``-rejection rule is gone: it existed only because
the old packing used ``|`` as an unescaped separator.

Element and dynamic-placeholder nodes never carry ``l3``: this module only ever
looks at ``data.l3`` on nodes that ``node_to_device_map`` resolves to a real device,
so a stray ``l3`` key on a non-device node is silently never read (the same posture
``node_to_device_map`` already takes toward every other device-only field).

``walk_l3_nodes`` (S10 review fix, round 2) is the ONE per-node canvas walk: it
parses every l3-carrying node's ``data.l3`` exactly once and both
``_collect_l3_intent`` (behind ``parse_l3_intent``/``parse_l3_intent_tolerant``,
which merge across nodes resolving to the same device) and
``l3_validation.py``'s ``validate_canvas_l3`` (which validates per node, no merge)
build off its result, so a canvas is never parsed twice by one caller (e.g.
``fork_save_service.gate_l3_intent``, which needs both the merged intent to write
and the per-node candidates to validate).

Two entry points parse a whole canvas, both deduplicating on ``route_key`` and both
implementing R10 (an empty ``routes: []`` on a node is no intent at all: the device
is absent from the result, not mapped to an empty list) and R5(a) (two nodes
resolving to the same device MERGE their routes rather than the second node
overwriting the first):

- ``parse_l3_intent``: strict. Raises ``L3IntentMalformed`` on the first malformed
  node encountered, in canvas node order. Used by validation and by the fork save
  path, both of which must refuse a malformed shape rather than silently drop it.
- ``parse_l3_intent_tolerant``: forgiving (R4 review fix on 2ade362c). A malformed
  node is dropped with one WARNING log naming the node, and parsing continues; used
  only by fork-on-activation (``fork_service.create_fork``), which must never gate
  the reservation on drift a topology edit introduced after the booking was already
  judged valid.

A switch whose merged, deduplicated routes number more than
``herd_common.l3_route_limit.MAX_ROUTES_PER_SWITCH`` (issue #1493) is malformed in
every one of its nodes, judged once in ``walk_l3_nodes``, so both entry points and
the validation pass treat it like any other malformed node.
"""

from __future__ import annotations

import ipaddress
import logging
import uuid
from dataclasses import dataclass
from functools import cached_property
from typing import Any, Callable

from herd_common.l3_route_identity import route_identity_key
from herd_common.l3_route_limit import MAX_ROUTES_PER_SWITCH, route_limit_exceeded

from app.services.canvas_nodes import node_to_device_map

logger = logging.getLogger(__name__)

_ALLOWED_ROUTE_KEYS = frozenset({"destination", "next_hop", "interface", "virtual_router"})
_MAX_FIELD_LENGTH = 64
# The refusal of a destination holding `%`, an IPv6 zone id (issue #1803).
ZONE_ID_REFUSAL = "'destination' must not hold an IPv6 zone id ('%')"


class L3IntentMalformed(Exception):
    """Raised when one device node's ``data.l3`` does not match the ADR 0014 shape.

    ``node_id`` is the React Flow node id carrying the bad shape; ``message`` is a
    short, human-readable reason. The write paths (fork save, fork create) map this
    to a 422 ``{"error": "l3_intent_malformed", "node_id", "message"}``; the
    validation pass (``l3_validation.py``) instead catches it per node and reports it
    as an ``l3_malformed`` ``InvalidRoute`` entry so one malformed switch does not
    stop validation of the rest of the topology.
    """

    def __init__(self, node_id: str, message: str):
        self.node_id = node_id
        self.message = message
        super().__init__(f"{node_id}: {message}")


@dataclass(frozen=True)
class RouteSpec:
    """One parsed route from a device node's ``data.l3.routes`` entry.

    Mirrors the ``Layer 3 Switch`` config schema's ``routes`` item shape
    (``services/common/herd_common/device_config.py``) plus the optional
    ``virtual_router`` grouping ADR 0014 adds. ``virtual_router`` is not validated
    against the device's own config in phase 1 (ADR 0014 Decision 5, a named
    follow-up). ``destination`` is canonicalized (R5(c)) via
    ``ipaddress.ip_network(value, strict=False)`` when parseable, and kept verbatim
    otherwise so validation still reports ``l3_bad_destination`` for it.

    ``source_index`` (S12 review fix, round 2) is this route's position in the
    ORIGINAL ``data.l3.routes`` array, before any duplicate collapse. Defaulted
    to ``-1`` for construction sites (mostly tests, and the reconcile's own
    ``RouteSpec`` values built from persisted rows) that do not carry an
    originating list position; ``InvalidRoute.index`` always reports this value,
    never a post-collapse ``enumerate()`` position, so a route after a collapsed
    duplicate reports the position the user actually sees in the editor.
    """

    destination: str
    next_hop: str | None
    interface: str
    virtual_router: str | None
    source_index: int = -1

    # Computed once per spec and kept (issue #1493 review): the parse, the per-switch
    # route limit, and the merge each read it, and each computation parses the
    # destination again. `cached_property` stores into the instance `__dict__`
    # directly, so it works on this frozen dataclass and is not a field (equality and
    # hashing are unchanged). The value is the same function of the same four fields.
    @cached_property
    def route_key(self) -> str:
        """The reconcile/uniqueness identity: all four fields, JSON-packed (S4
        review fix, round 2): two routes differing only by ``virtual_router`` are
        distinct identities. Delegates to
        ``herd_common.l3_route_identity.route_identity_key`` (issue #757, ADR 0014
        addendum X-E) so the packing formula lives in one place shared with
        execution. ``ensure_ascii=False`` (#758 fix, carried by the shared helper):
        the default ``ensure_ascii=True`` would \\uXXXX-escape every non-ASCII
        character to six bytes each, inflating a 64-character non-ASCII field far
        past what a fixed column width can hold; UTF-8 output keeps the worst case
        bounded (see the ``fork_l3_routes.route_key`` column, now ``Text``)."""
        return route_identity_key(
            self.destination, self.interface, self.next_hop, self.virtual_router
        )


def _require_string(node_id: str, value: Any, field_name: str, *, required: bool) -> str | None:
    """Validate one field's shape and normalize an optional empty string to null.

    R5(b): an optional field submitted as ``""`` normalizes to ``None`` rather than
    being carried through as a literal empty string (a route's ``next_hop`` or
    ``virtual_router`` of ``""`` means "not set", not "set to the empty string").
    """
    if value is None:
        if required:
            raise L3IntentMalformed(node_id, f"'{field_name}' is required")
        return None
    if not isinstance(value, str):
        raise L3IntentMalformed(node_id, f"'{field_name}' must be a string")
    if required and not value:
        raise L3IntentMalformed(node_id, f"'{field_name}' must be a non-empty string")
    if len(value) > _MAX_FIELD_LENGTH:
        raise L3IntentMalformed(
            node_id, f"'{field_name}' must be at most {_MAX_FIELD_LENGTH} characters"
        )
    if "\x00" in value:
        # Each field is written to a column of the fork's route rows, and no
        # database column takes a NUL character.
        raise L3IntentMalformed(node_id, f"'{field_name}' must not hold a NUL character")
    if not required and not value:
        return None
    return value


def _parse_node_l3_full(node_id: str, l3_data: Any) -> tuple[list[RouteSpec], list[int]]:
    """Core parse behind ``parse_node_l3``: also returns the ORIGINAL indices of
    any routes collapsed as duplicates (S12 review fix, round 2), for
    ``l3_validation.py`` to report as informational ``l3_duplicate_route``
    entries. ``parse_node_l3`` (the public, widely-used entry point) discards
    the second element for callers that only want the deduped routes.

    Shape only: the per-switch route limit (issue #1493) is judged after the
    merge across nodes, in ``walk_l3_nodes``, since one node cannot see the
    other nodes naming its switch.
    """
    if not isinstance(l3_data, dict) or set(l3_data.keys()) != {"routes"}:
        raise L3IntentMalformed(node_id, "'l3' must be an object with exactly one key: 'routes'")

    routes_raw = l3_data["routes"]
    if not isinstance(routes_raw, list):
        raise L3IntentMalformed(node_id, "'l3.routes' must be a list")

    parsed: list[RouteSpec] = []
    seen_keys: set[str] = set()
    duplicate_indices: list[int] = []
    for index, item in enumerate(routes_raw):
        if not isinstance(item, dict):
            raise L3IntentMalformed(node_id, f"route at index {index} must be an object")
        extra_keys = set(item.keys()) - _ALLOWED_ROUTE_KEYS
        if extra_keys:
            raise L3IntentMalformed(
                node_id,
                f"route at index {index} has unexpected key(s): {sorted(extra_keys)}",
            )
        destination = _require_string(
            node_id, item.get("destination"), "destination", required=True
        )
        interface = _require_string(node_id, item.get("interface"), "interface", required=True)
        next_hop = _require_string(node_id, item.get("next_hop"), "next_hop", required=False)
        virtual_router = _require_string(
            node_id, item.get("virtual_router"), "virtual_router", required=False
        )
        if "%" in destination:
            # An IPv6 zone id names the link of one link-local address; a route's
            # destination is a prefix, and its egress is `interface`. It is also not
            # kept short: the canonical form below keeps the zone and appends the
            # prefix length, so a 64-character `fe80::1%<zone>` became 68 characters,
            # past `fork_l3_routes.destination` (varchar(64), SQLSTATE 22001).
            raise L3IntentMalformed(node_id, ZONE_ID_REFUSAL)
        try:
            # Without a zone id the canonical form is at most 43 characters
            # (`ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff/128`), within the column.
            destination = str(ipaddress.ip_network(destination, strict=False))
        except ValueError:
            pass  # kept verbatim; the validation pass reports l3_bad_destination
        spec = RouteSpec(
            destination=destination,
            next_hop=next_hop,
            interface=interface,
            virtual_router=virtual_router,
            source_index=index,
        )
        if spec.route_key in seen_keys:
            duplicate_indices.append(index)
            continue
        seen_keys.add(spec.route_key)
        parsed.append(spec)
    return parsed, duplicate_indices


def parse_node_l3(node_id: str, l3_data: Any) -> list[RouteSpec]:
    """Parse one node's ``data.l3`` value into deduplicated ``RouteSpec`` rows.

    Raises ``L3IntentMalformed`` for any shape violation (ADR 0014 Decision 1):
    ``l3`` must be an object whose only key is ``routes``; ``routes`` must be a
    list; each item must be an object with exactly the allowed keys, ``destination``
    and ``interface`` required non-empty strings (max 64 chars), ``next_hop`` and
    ``virtual_router`` optional strings (max 64 chars) or null.

    Duplicate ``route_key`` values within the list collapse to the first
    occurrence rather than raising, matching the resolver's own set semantics;
    each surviving route's ``source_index`` is its ORIGINAL position, so a route
    after a collapsed duplicate does not silently shift (S12). Callers that also
    need the collapsed indices (to report them) use ``_parse_node_l3_full`` via
    ``walk_l3_nodes``.

    No production path calls this: every canvas parse goes through
    ``walk_l3_nodes``, which also applies the per-switch route limit (issue
    #1493) to the routes merged across all of a switch's nodes. This function
    sees one node only, so it checks the shape and nothing else.
    """
    routes, _duplicate_indices = _parse_node_l3_full(node_id, l3_data)
    return routes


def canvas_has_l3(canvas: dict) -> bool:
    """True if any node in the canvas carries a ``data.l3`` key at all.

    A pure presence check with no parsing (never raises), so a caller can decide
    whether the L3 pass, and the extra ``resolve_canvas_wiring`` call and inventory
    round trips it needs, is worth running at all before doing any of that work
    (ADR 0014 Decision 5: a topology with no ``data.l3`` anywhere must make no
    inventory call). Over-inclusive by design: a stray ``l3`` key on a
    non-device node (never read by the parser) still makes this True, which just
    means one harmless extra ``resolve_canvas_wiring`` call in that corner case.
    """
    nodes = canvas.get("nodes") or []
    return any((node.get("data") or {}).get("l3") is not None for node in nodes)


# One well-formed, non-empty-routes node's parse result: (node_id, device_id,
# routes, duplicate_indices). One malformed node's: (node_id, device_id, the
# raised exception).
L3NodeCandidate = tuple[str, uuid.UUID, list[RouteSpec], list[int]]
L3NodeMalformed = tuple[str, uuid.UUID, L3IntentMalformed]


def walk_l3_nodes(canvas: dict | None) -> tuple[list[L3NodeCandidate], list[L3NodeMalformed]]:
    """One per-node canvas walk (S10 review fix, round 2): parses every device
    node's ``data.l3`` exactly once, in canvas node order. Both
    ``_collect_l3_intent`` (which merges candidates across nodes resolving to
    the same device) and ``l3_validation.py``'s ``validate_canvas_l3`` (which
    validates per node, no merge) build off this single result, so a caller
    that needs both (``fork_save_service.gate_l3_intent``) parses the canvas
    once, not twice.

    R10: a node whose ``data.l3`` parses to an empty routes list is absent from
    ``candidates`` entirely (no malformed entry either): empty intent is no
    intent. A node with no ``data.l3`` key, or that resolves to no device
    (an element or dynamic-placeholder node, or a node whose device id fails to
    parse as a UUID), is silently skipped, same as every other reader of
    ``node_to_device_map``.

    The per-switch route limit (issue #1493) is applied here, after the
    per-node parse, by ``_refuse_switches_over_the_route_limit``: a switch whose
    merged, deduplicated routes number more than
    ``herd_common.l3_route_limit.MAX_ROUTES_PER_SWITCH`` has every one of its
    nodes moved from ``candidates`` to ``malformed``. Every reader of this walk
    (save, both validate routes, fork-on-activation) therefore refuses it the
    same way it refuses a malformed shape.
    """
    if not canvas:
        return [], []
    nodes = canvas.get("nodes") or []
    device_map = node_to_device_map(canvas)
    candidates: list[L3NodeCandidate] = []
    malformed: list[L3NodeMalformed] = []
    # Canvas node order of every entry, so the per-switch limit below can turn a
    # candidate into a malformed entry without breaking "first in canvas order".
    order: dict[str, int] = {}
    for node in nodes:
        node_id = node.get("id")
        if node_id is None:
            continue
        device_id = device_map.get(node_id)
        if device_id is None:
            continue
        l3_data = (node.get("data") or {}).get("l3")
        if l3_data is None:
            continue
        order.setdefault(node_id, len(order))
        try:
            routes, duplicate_indices = _parse_node_l3_full(node_id, l3_data)
        except L3IntentMalformed as exc:
            malformed.append((node_id, device_id, exc))
            continue
        if not routes:
            continue
        candidates.append((node_id, device_id, routes, duplicate_indices))
    return _refuse_switches_over_the_route_limit(candidates, malformed, order)


def route_limit_message(device_id: uuid.UUID, count: int) -> str:
    """The refusal text for a switch over the route limit (issue #1493): names the
    switch by its device id, the distinct route count, and the limit."""
    return (
        f"switch {device_id} has {count} distinct routes; "
        f"a switch carries at most {MAX_ROUTES_PER_SWITCH}"
    )


def _refuse_switches_over_the_route_limit(
    candidates: list[L3NodeCandidate],
    malformed: list[L3NodeMalformed],
    order: dict[str, int],
) -> tuple[list[L3NodeCandidate], list[L3NodeMalformed]]:
    """The per-switch route limit (issue #1493), judged on what a save would store.

    A switch's routes are counted the way ``merge_candidates_by_device`` stores them:
    every well-formed node naming the switch, merged, deduplicated on ``route_key``,
    so a duplicate never counts twice and two nodes cannot each stay under the limit
    while their switch goes over it. That is the same set execution's drive gate
    later counts (``herd_common.l3_route_limit``), so this pre-check equals the
    judge. Every node of an over-limit switch becomes a malformed entry with the
    same message, in canvas node order: the save answers 422
    ``l3_intent_malformed``, validation reports ``l3_malformed`` on each node, and
    fork-on-activation drops the switch's intent with a warning, exactly like any
    other malformed node.
    """
    keys_by_device: dict[uuid.UUID, set[str]] = {}
    for _node_id, device_id, routes, _duplicate_indices in candidates:
        keys_by_device.setdefault(device_id, set()).update(r.route_key for r in routes)
    over = {
        device_id: len(keys)
        for device_id, keys in keys_by_device.items()
        if route_limit_exceeded(len(keys))
    }
    if not over:
        return candidates, malformed
    kept: list[L3NodeCandidate] = []
    for candidate in candidates:
        node_id, device_id, _routes, _duplicate_indices = candidate
        if device_id in over:
            message = route_limit_message(device_id, over[device_id])
            malformed.append((node_id, device_id, L3IntentMalformed(node_id, message)))
        else:
            kept.append(candidate)
    malformed.sort(key=lambda entry: order[entry[0]])
    return kept, malformed


def merge_candidates_by_device(
    candidates: list[L3NodeCandidate],
) -> dict[uuid.UUID, list[RouteSpec]]:
    """R5(a): merge per-node route lists sharing a device id into one map, keyed
    by device id, deduplicated on ``route_key`` (first occurrence in canvas node
    order wins a cross-node collision). Shared by ``_collect_l3_intent`` and by
    ``fork_save_service.gate_l3_intent`` (which calls ``walk_l3_nodes`` directly
    to also get the per-node candidates for validation, S10).
    """
    result: dict[uuid.UUID, list[RouteSpec]] = {}
    seen_by_device: dict[uuid.UUID, set[str]] = {}
    for _node_id, device_id, routes, _duplicate_indices in candidates:
        bucket = result.setdefault(device_id, [])
        seen = seen_by_device.setdefault(device_id, set())
        for route in routes:
            if route.route_key in seen:
                continue
            seen.add(route.route_key)
            bucket.append(route)
    return {device_id: routes for device_id, routes in result.items() if routes}


def _collect_l3_intent(
    canvas: dict | None,
    *,
    on_malformed: Callable[[L3IntentMalformed], None],
) -> dict[uuid.UUID, list[RouteSpec]]:
    """Shared walk behind ``parse_l3_intent`` and ``parse_l3_intent_tolerant``.

    ``on_malformed`` decides what happens to a node whose ``data.l3`` fails to
    parse: raising it (strict) or logging and continuing (tolerant). Built on
    ``walk_l3_nodes``/``merge_candidates_by_device`` (S10): malformed nodes are
    dispatched to ``on_malformed`` in canvas node order (so the strict path
    still raises on the FIRST malformed node), then well-formed candidates are
    merged by device.
    """
    candidates, malformed = walk_l3_nodes(canvas)
    for _node_id, _device_id, exc in malformed:
        on_malformed(exc)
    return merge_candidates_by_device(candidates)


def parse_l3_intent(canvas: dict | None) -> dict[uuid.UUID, list[RouteSpec]]:
    """Parse every device node's ``data.l3`` in one canvas (ADR 0014 Decision 1).

    Returns a map of device id to its (deduplicated, merged-across-nodes) route
    list; a device with no L3 intent is simply absent from the map. Raises
    ``L3IntentMalformed`` on the first malformed node encountered (in canvas node
    order): both fork write paths that call this directly (the validation pass,
    and the save path via ``gate_l3_intent``) must refuse a malformed shape, not
    silently drop it. Fork-on-activation uses ``parse_l3_intent_tolerant`` instead.
    """

    def _raise(exc: L3IntentMalformed) -> None:
        raise exc

    return _collect_l3_intent(canvas, on_malformed=_raise)


def parse_l3_intent_tolerant(canvas: dict | None) -> dict[uuid.UUID, list[RouteSpec]]:
    """Like ``parse_l3_intent``, but never raises (R4 review fix on 2ade362c).

    A malformed node's ``data.l3`` is dropped with one WARNING log naming the node
    and parsing continues; every well-formed node's routes are still collected.
    Used only by ``fork_service.create_fork``: activation must not gate on L3
    intent, since the reservation create already judged the topology and drift
    introduced after booking must not strand an ACTIVE reservation with no fork.
    """

    def _warn(exc: L3IntentMalformed) -> None:
        logger.warning(
            "l3_intent_dropped_at_activation node_id=%s message=%s",
            exc.node_id,
            exc.message,
        )

    return _collect_l3_intent(canvas, on_malformed=_warn)


__all__ = [
    "L3IntentMalformed",
    "L3NodeCandidate",
    "L3NodeMalformed",
    "RouteSpec",
    "canvas_has_l3",
    "merge_candidates_by_device",
    "parse_l3_intent",
    "parse_l3_intent_tolerant",
    "parse_node_l3",
    "route_limit_message",
    "walk_l3_nodes",
]
