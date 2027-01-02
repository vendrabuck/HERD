"""Fork save-reconcile: the release-before-build set arithmetic (issue #25 P3a).

This is the heart of ADR 0006 Decision 3 and Decision 4. A save takes the fork's
submitted canvas, resolves it to an intended physical-wiring set exactly as
fork-on-activation does, diffs that set against the fork's stored ``fork_connections``
by canonical connection identity, and applies the delta release-before-build inside
one transaction that also appends a ``fork_versions`` row through
``commit_fork_with_new_version``.

Connection identity (ADR 0001, lines 233-239) is
``(device_a_id, port_a, device_b_id, port_b, layer)`` with the two endpoints
normalized to a canonical order, so an A-to-B wire and a B-to-A wire are one
connection. The set arithmetic is:

- ``to_release = old MINUS new`` (deleted first, returning capacity),
- ``to_build   = new MINUS old`` (inserted second),
- ``unchanged  = old INTERSECT new`` (left untouched).

``resolve_canvas_wiring`` (issue #531) resolves each canvas edge to a physical path
constrained to that edge's own ``data.source_port_name``/``data.target_port_name``
when the canvas carries them, so N canvas edges between the same device pair with
distinct ports resolve to N distinct hops instead of collapsing to one. It does NOT
read ``data.layer``: every resolved hop stays a hardcoded L1 ``WireSpec`` by design,
because the execution service derives L2 membership and L3 adjacency from the
recorded L1 hops (ADR 0009 option C) and filters fork rows to layer "L1"
(``_fetch_fork_intended_wires``); writing "L2"/"L3" into the row layer would make
execution drop those rows from every reconcile. The per-line layer question is
tracked separately on issue #531 and is out of scope here.

Cross-reservation port-claim enforcement (Decision 4) runs after computing
``to_build``: a physical (device, port) endpoint wired by another ACTIVE fork may
not be claimed here, and a hit fails the save with 409. Both the reconcile staging
and the port-claim query re-run inside the version-allocation retry loop (ADR open
risk 2), so a save that lost the version race recomputes against the winner's
now-committed rows rather than half-applying.

Issue #721 (2026-09-04 review sweep) found that the plain claim SELECT alone is not
enough: two concurrent saves on two different forks run at Postgres READ COMMITTED,
so neither's claim query sees the other's uncommitted inserts, textbook write skew,
and the version-allocation retry that was meant to catch the residual window only
ever fires for a same-fork conflict, which this check never flags in the first
place (its own rows are excluded). ``lock_port_claims`` closes the window: it takes
a transaction-scoped Postgres advisory lock over every claimed ``(device_id, port)``
pair, keyed exactly like reservations' ``_acquire_device_locks``, immediately before
``assert_no_port_claims`` runs. The loser blocks until the winner's transaction
commits or rolls back, so its own claim check then reads the winner's committed
rows and 409s correctly instead of racing past it. Both helpers are shared with
``fork_service.create_fork``, whose activation-time snapshot never ran this check at
all (ADR 0006 amendment): the same collision was reachable there with zero
concurrency, since two reservations forking the same topology simply both
materialize the same hops with nothing to object.

ADR 0014 phase 1 (issue #34), restructured by the R1-R3 review fixes on 2ade362c:
``node_to_device_map``, ``node_to_element_map``, and ``classify_element_edge`` now
live in the leaf module ``canvas_nodes.py`` and are re-exported here for existing
importers. ``gate_l3_intent`` no longer resolves wiring or parses intent itself
(R3): the caller (``routes/forks.py``'s ``save_fork_internal``) resolves the canvas
via ``resolve_canvas_wiring`` and calls ``gate_l3_intent`` with that resolution
BEFORE taking the fork row's ``FOR UPDATE`` lock, so the gate's inventory HTTP
calls never run while any lock is held; ``save_fork`` itself now takes the already
-resolved wiring and already-parsed (and already-gated) intent as parameters,
so the version-allocation retry loop's reapply covers only the set arithmetic,
never a second resolve or a second gate call.
"""

import asyncio
import hashlib
import heapq
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, TypeVar

from fastapi import HTTPException
from herd_common import advisory_lock
from herd_common.fork_write_order import WriteOrder
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.connection import SHARING_SHARED, Connection
from app.models.fork import (
    ForkConnection,
    ForkL3Route,
    ForkStatus_ACTIVE,
    ForkVersion,
    ReservationFork,
)
from app.schemas.pathfind import PathHop
from app.schemas.topology import InvalidEdge
from app.services.canvas_nodes import (
    classify_element_edge,
    edge_port_constraints,
    node_to_device_map,
    node_to_element_map,
)
from app.services.canvas_shape import readable_canvas_or_none
from app.services.device_types import (
    LAYER_1_SWITCH,
    DeviceTypesUnavailable,
    fetch_device_types,
)
from app.services.fork_device_set import take_device_set
from app.services.fork_instances import (
    draw_instances,
    release_instances,
    require_instances_drawn,
)
from app.services.fork_write_order import take_turn
from app.services.l3_intent import L3NodeCandidate, RouteSpec
from app.services.l3_validation import route_causes_invalid, validate_canvas_l3
from app.services.pathfind_service import build_adjacency_graph, choose_path
from app.services.version_service import commit_fork_with_new_version

logger = logging.getLogger(__name__)

# One cable of a path: (device, port it leaves on, next device, port it enters on).
Hop = tuple[uuid.UUID, str, uuid.UUID, str]


@dataclass(frozen=True)
class WireSpec:
    """One resolved physical hop of the intended wiring, before it becomes a row."""

    device_a_id: uuid.UUID
    port_a: str
    device_b_id: uuid.UUID
    port_b: str
    layer: str
    physical_connection_id: uuid.UUID | None = None
    # The key of the line this hop serves (``line_keys``: its canvas edge id, issue
    # #345 P3b). Carried through resolve to persistence so the execution consumer can
    # group the hops of one line. Deliberately absent from the identity helpers below,
    # so a line drawn again over the same cables reconciles as unchanged, not
    # release+build; the save then writes the new id on the rows it keeps (#2283).
    edge_key: str | None = None


@dataclass(frozen=True)
class SkippedConstrainedEdge:
    """A port-constrained canvas edge no physical path satisfies (issue #1007).

    The resolver never falls back to an unconstrained path for such an edge (issue
    #531), so it contributes no hop; the save names it in its answer instead of
    dropping it silently. Ports are the edge's chosen names as read by
    ``edge_port_constraints`` (None means that side was unconstrained).
    """

    edge_id: str | None
    source_device_id: uuid.UUID
    target_device_id: uuid.UUID
    source_port_name: str | None
    target_port_name: str | None


@dataclass
class ForkSaveResult:
    """The reconcile outcome the endpoint returns (ADR 0006 Decision 2 contract)."""

    fork_id: uuid.UUID
    version_number: int
    released: list[WireSpec]
    built: list[WireSpec]
    unchanged_count: int
    # ADR 0012 phase 1 (issue #22): count of device-to-element attachment edges the
    # resolver recognized and skipped explicitly. Additive; defaults to 0 so every
    # other ForkSaveResult construction site (prune, version-race retries) is
    # unaffected.
    element_attachments_skipped: int = 0
    # ADR 0014 phase 1 (issue #34): counts from the same save's Layer 3
    # routing-intent set reconcile (fork_l3_routes). Additive, default 0.
    l3_routes_built: int = 0
    l3_routes_released: int = 0
    # Issue #1007: port-constrained edges the save built nothing for. Additive,
    # default empty.
    constrained_edges_skipped: tuple[SkippedConstrainedEdge, ...] = ()


@dataclass
class ForkPruneResult:
    """The device-prune outcome (ADR 0009 Decision 6 REMOVE half, issue #459).

    ``changed`` is True iff a fork_versions row was appended: wiring or Layer 3
    routing intent (ADR 0014 phase 1, issue #34) was released, or the rows had to be
    grouped into their lines again (issue #2283). A no-op replay returns the current
    latest version with ``changed`` False so the caller stages nothing.
    """

    fork_id: uuid.UUID
    version_number: int
    changed: bool
    released: list[WireSpec]


def assert_endpoints_are_members(canvas: dict | None, member_device_ids: set[uuid.UUID]) -> None:
    """Refuse a canvas whose endpoint devices fall outside the reservation (D2, the
    2026-09-04 sweep's fork endpoint-membership finding).

    Checks ``node_to_device_map(canvas).values()`` ONLY: a network element node is
    not a device (``node_to_device_map`` never includes one) and a resolved path's
    transit devices are never checked here, since transit gear on a resolved path is
    legitimately non-member. A node whose device id does not parse as a UUID is
    already dropped by ``node_to_device_map``, so it cannot hide a violation. Raises
    409 with a stable, machine-readable detail naming every offending device so the
    caller can PATCH-add or remove it. Admins are not exempt.
    """
    if not canvas:
        return
    offending = {
        device_id
        for device_id in node_to_device_map(canvas).values()
        if device_id not in member_device_ids
    }
    if offending:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "fork_device_not_member",
                "device_ids": sorted(str(device_id) for device_id in offending),
            },
        )


async def assert_endpoints_are_members_of_the_newest_set(
    db: AsyncSession,
    canvas: dict | None,
    member_device_ids: set[uuid.UUID],
    reservation_id: uuid.UUID,
    device_set_number: int | None,
) -> None:
    """``assert_endpoints_are_members``, for a write judged before it takes its number
    (TOPO-ORDER-3).

    A canvas that names another device is refused under an older number by
    ``take_device_set``, so the caller sends the present set, and by its devices under any
    other. Either refusal ends the request and rolls back, so it keeps no number. A canvas
    that passes takes none here: the write itself does, in its own transaction.
    """
    try:
        assert_endpoints_are_members(canvas, member_device_ids)
    except HTTPException:
        await take_device_set(db, reservation_id, device_set_number)
        raise


@dataclass(frozen=True)
class UnwireableEdge:
    """A canvas edge between two devices that has a cable path, but whose every path
    needs a Layer 1 cable that a link between another device pair of the canvas
    already uses (BB-PATH-3), so it gets no path. ``index`` is the edge's position in
    the canvas, ``edge_id`` its id as text (empty when it has none), ``layer`` its
    drawn layer."""

    index: int
    edge_id: str
    source_device_id: uuid.UUID
    target_device_id: uuid.UUID
    layer: str | None


@dataclass(frozen=True)
class CanvasWiringResolution:
    """The result of resolving a canvas's committed edges (ADR 0012 phase 1).

    ``specs`` is unchanged from what ``resolve_canvas_wiring`` returned before this
    phase. ``element_attachments_skipped`` counts the device-to-element edges the
    resolver recognized and skipped explicitly: a network element edge never becomes a
    hop (decision 2), so it contributes no WireSpec, but the skip is now counted rather
    than falling through the generic unresolvable-endpoint branch indistinguishably
    from a genuinely broken edge.

    ``link_paths`` (BB-PATH-2) maps each link of the canvas that got a path to that
    path's cables, from the link's first end to its second (see ``link_identity``);
    a save or an activation stores it on the version it writes. ``unwireable_edges``
    are the edges BB-PATH-3 left with no path, in canvas order (only with a context).
    """

    specs: list[WireSpec]
    element_attachments_skipped: int = 0
    # Issue #1007: port-constrained edges no path satisfies, in canvas edge order.
    constrained_edges_skipped: tuple[SkippedConstrainedEdge, ...] = ()
    link_paths: dict[tuple, tuple[Hop, ...]] = field(default_factory=dict)
    unwireable_edges: tuple[UnwireableEdge, ...] = ()


# BB-PATH-5: how many times a save or an activation runs path choice before it is
# refused with 409.
PATH_CHOICE_ATTEMPTS = 3

FORK_WIRING_CHANGED_MESSAGE = (
    "The reservation's wiring was changed by another save while this one was being "
    "prepared; retry the save"
)
DEVICE_TYPES_UNAVAILABLE_DETAIL = (
    "Could not read device types from inventory to choose the wiring paths; nothing was "
    "changed. Retry the request."
)

# BB-PATH-3: the validation reason, and the save's refusal, for an edge that has a
# cable path but whose every path needs a Layer 1 cable another device pair of the
# canvas already uses.
LAYER1_PATH_TAKEN_REASON = "layer1_path_taken"
LINKS_UNWIREABLE_MESSAGE = (
    "Every cable path of one or more lines needs a Layer 1 cable that a line between "
    "other devices already uses; nothing was changed"
)


def unwireable_as_invalid_edges(edges: tuple[UnwireableEdge, ...]) -> list[InvalidEdge]:
    """``edges`` in validation's form, reason ``LAYER1_PATH_TAKEN_REASON``."""
    return [
        InvalidEdge(
            edge_id=edge.edge_id,
            source_device_id=edge.source_device_id,
            target_device_id=edge.target_device_id,
            layer=edge.layer,
            reason=LAYER1_PATH_TAKEN_REASON,
        )
        for edge in edges
    ]


# A fork saved before link paths were stored: a row on a link's present path that was
# recorded under an edge another link of the last saved canvas names costs this much
# more than one of its own, so the fallback follows the link's own rows wherever they
# reach (BB-PATH-2).
_FOREIGN_ROW_COST = 1_000_000
# A row recorded under an edge id no link of the last saved canvas names (its line was
# deleted and drawn again before the upgrade) belongs to no link the fallback can name:
# it costs more than a row of the link's own, so a link never leaves its own rows for
# it, and less than a row of another named link, so a redrawn link keeps its stale rows
# rather than take that link's (review U1). So a path of fewer than 1,000 rows of the
# link's own (or with no id) costs less than any path with a stale row on it.
_STALE_ROW_COST = 1_000


class RestartPathChoice(Exception):
    """Path choice ran against a state that changed before the claim check (BB-PATH-5).

    ``refusal`` is the 409 the caller answers once ``PATH_CHOICE_ATTEMPTS`` are spent.
    """

    def __init__(self, refusal: HTTPException) -> None:
        super().__init__("path choice must run again")
        self.refusal = refusal


def _cable_key(da: uuid.UUID, pa: str | None, db_dev: uuid.UUID, pb: str | None) -> tuple:
    return tuple(sorted(((str(da), pa or ""), (str(db_dev), pb or ""))))


def link_identity(
    source: uuid.UUID, target: uuid.UUID, source_port: str | None, target_port: str | None
) -> tuple:
    """A link is its two devices and its chosen ports, either way round, not its canvas
    edge id (BB-PATH-2). An unchosen port reads as the empty name. The two ends are in
    a fixed order, the first being the smaller ``(device id text, port)``."""
    return _cable_key(source, source_port, target, target_port)


def device_lines(canvas: dict | None) -> list[tuple[int, tuple]]:
    """The lines of a canvas that ask for wiring, in canvas order: each committed (not a
    proposal) edge between two device nodes, as its position in ``edges`` and its info
    ``(source device, target device, source port, target port, edge id)``. An edge that
    ends on a network element, or on no known device, is not one. The one reading of
    this shared by the resolver and by everything that matches a stored wire to a line."""
    canvas = canvas or {}
    node_to_device = node_to_device_map(canvas)
    node_to_element = node_to_element_map(canvas)
    lines: list[tuple[int, tuple]] = []
    for idx, edge in enumerate(canvas.get("edges") or []):
        if (edge.get("data") or {}).get("isProposal"):
            continue
        if classify_element_edge(edge, node_to_device, node_to_element) is not None:
            continue
        source = node_to_device.get(edge.get("source"))
        target = node_to_device.get(edge.get("target"))
        if source is None or target is None:
            continue
        # Per-edge port constraints (issue #531), read through the helper the
        # validator shares (issue #1007) so the two judges cannot drift.
        source_port, target_port = edge_port_constraints(edge)
        edge_id = str(edge["id"]) if edge.get("id") is not None else None
        lines.append((idx, (source, target, source_port, target_port, edge_id)))
    return lines


def _made_line_key(identity: tuple) -> str:
    """The key of a line whose edge id cannot serve as one (see ``line_keys``)."""
    text = "|".join(part for end in identity for part in end)
    return f"line:{hashlib.sha256(text.encode()).hexdigest()[:40]}"


def line_keys(lines: list[tuple[int, tuple]]) -> dict[tuple, str]:
    """The key each line of a canvas gives its wiring rows (``edge_key``), by the line's
    ``link_identity``: the id of its first edge, so execution can group the hops of one
    line. A line drawn with no id, or whose id another line of the canvas already uses,
    gets a key made from its identity instead, so no two lines share a group."""
    keys: dict[tuple, str] = {}
    used: set[str] = set()
    for _idx, info in lines:
        identity = link_identity(*info[:4])
        if identity in keys:
            continue
        edge_id = info[4]
        keys[identity] = (
            edge_id if edge_id is not None and edge_id not in used else _made_line_key(identity)
        )
        used.add(keys[identity])
    return keys


def _hops_of(path: list[PathHop]) -> tuple[Hop, ...]:
    return tuple(
        (first.device_id, first.port_out, second.device_id, second.port_in)
        for first, second in zip(path, path[1:])
    )


def _reversed_hops(hops: tuple[Hop, ...]) -> tuple[Hop, ...]:
    return tuple((db_dev, pb, da, pa) for da, pa, db_dev, pb in reversed(hops))


def _path_of(hops: tuple[Hop, ...]) -> list[PathHop]:
    path = [PathHop(device_id=hops[0][0], port_in=None, port_out=hops[0][1])]
    for position, (_da, _pa, db_dev, pb) in enumerate(hops):
        nxt = hops[position + 1][1] if position + 1 < len(hops) else None
        path.append(PathHop(device_id=db_dev, port_in=pb, port_out=nxt))
    return path


def _starts_at_first_end(info: tuple, key: tuple) -> bool:
    source, _target, source_port, _target_port, _edge_key = info
    return (str(source), source_port or "") == key[0]


def _link_hops(path: list[PathHop], info: tuple, key: tuple) -> tuple[Hop, ...]:
    """The cables of ``path`` (from the edge's source to its target), from the link's
    first end to its second."""
    hops = _hops_of(path)
    return hops if _starts_at_first_end(info, key) else _reversed_hops(hops)


def _edge_path(hops: tuple[Hop, ...], info: tuple, key: tuple) -> list[PathHop]:
    """The inverse of ``_link_hops``: the path from the edge's source to its target."""
    return _path_of(hops if _starts_at_first_end(info, key) else _reversed_hops(hops))


def link_paths_to_json(link_paths: dict[tuple, tuple[Hop, ...]]) -> list[dict]:
    """The stored form of ``link_paths`` (``fork_versions.link_paths``), sorted by link."""
    return [
        {
            "link": [list(end) for end in key],
            "hops": [[str(da), pa, str(db_dev), pb] for da, pa, db_dev, pb in hops],
        }
        for key, hops in sorted(link_paths.items())
    ]


def link_paths_from_json(stored) -> dict[tuple, tuple[Hop, ...]] | None:
    """Read ``fork_versions.link_paths``; None when it is NULL or not the stored form
    (a version written before link paths were stored)."""
    if not isinstance(stored, list):
        return None
    out: dict[tuple, tuple[Hop, ...]] = {}
    try:
        for entry in stored:
            ends = entry["link"]
            key = tuple((str(uuid.UUID(device)), str(port)) for device, port in ends)
            hops = tuple(
                (uuid.UUID(da), str(pa), uuid.UUID(db_dev), str(pb))
                for da, pa, db_dev, pb in entry["hops"]
            )
            if len(key) != 2 or not hops:
                return None
            out[key] = hops
    except (KeyError, TypeError, ValueError):
        return None
    return out


@dataclass
class ForkPathContext:
    """What path choice knows about one fork when it saves or activates.

    ``held`` is every port an ACTIVE fork other than this one has a wire on, less the
    ends of shared connections: the exclusive ports BB-PATH-1 goes around.
    ``old_identities`` is the fork's own wiring as path choice read it (BB-PATH-5).
    ``link_paths`` is what the fork's latest version stored for each of its links
    (BB-PATH-2), or None for a fork whose latest version was written before link paths
    were stored; only then are ``old_rows`` (the fork's wiring with each row's edge id)
    and ``previous_links`` (each link of the last saved canvas to its edge ids) read.
    ``device_types`` and ``layer1_cables`` cache what BB-PATH-3 learned from inventory.
    A context with no fork (``blind``) is validation's: nothing held, nothing kept.
    """

    fork_id: uuid.UUID | None
    held: frozenset[tuple[uuid.UUID, str]]
    old_identities: frozenset[tuple]
    link_paths: dict[tuple, tuple[Hop, ...]] | None = field(default_factory=dict)
    old_rows: tuple[tuple[uuid.UUID, str, uuid.UUID, str, str | None], ...] = ()
    previous_links: dict[tuple, frozenset[str]] = field(default_factory=dict)
    device_types: dict[uuid.UUID, str | None] = field(default_factory=dict)
    layer1_cables: set[tuple] = field(default_factory=set)

    @classmethod
    def blind(cls) -> "ForkPathContext":
        """Validation's context: places links as an activation with nothing held would
        (BB-PATH-3, BB-PATH-4), so it stays blind to claims."""
        return cls(fork_id=None, held=frozenset(), old_identities=frozenset())

    def recorded_path(self, info: tuple, phys_index: dict) -> list[PathHop] | None:
        """The path the latest version stored for this edge's link, when every cable on
        it still exists and is still one of the fork's wires (BB-PATH-2); else None.
        O(cables on the path)."""
        source, target, source_port, target_port, _edge_key = info
        key = link_identity(source, target, source_port, target_port)
        hops = (self.link_paths or {}).get(key)
        if not hops or source == target:
            return None
        for da, pa, db_dev, pb in hops:
            if (da, pa, db_dev, pb) not in phys_index:
                return None
            if connection_identity(da, pa, db_dev, pb, "L1") not in self.old_identities:
                return None
        path = _edge_path(hops, info, key)
        if path[0].device_id != source or path[-1].device_id != target:
            return None
        if source_port is not None and path[0].port_out != source_port:
            return None
        if target_port is not None and path[-1].port_in != target_port:
            return None
        return path

    def legacy_kept_paths(
        self, edge_infos: list[tuple | None], phys_index: dict
    ) -> list[list[PathHop] | None]:
        """BB-PATH-2 for a fork whose latest version stored no link paths: each edge
        whose link was in the last saved canvas keeps the cheapest path over the
        fork's own wires whose cable still exists, from its source on its chosen port
        to its target on its chosen port. A wire costs 1 when it was recorded under one
        of the link's own edges or under none, ``_STALE_ROW_COST`` when recorded under
        an edge id no link of the last saved canvas names, and ``_FOREIGN_ROW_COST``
        when recorded under an edge another link names, so the link's own wires are
        followed wherever they reach, a link whose wires carry a stale id keeps them
        beside another named link's wires, and a link that rides wires recorded under
        another edge still keeps them. Ties are broken as ``choose_path`` breaks them.
        The adjacency is built once, and each search stops when it reaches the source.
        Runs in a worker thread.

        A limit: this can move a link when another path over the fork's wires costs
        no more than its own. That needs a second route between the link's ends whose
        wires carry no edge id (rows written before migration 0008, or a line drawn
        with no id), or, for a link whose own wires carry a stale id, a route whose
        wires carry a stale id too (both lines deleted and drawn again under the old
        code); a tie goes to the smaller port names. The version a save writes stores the
        paths, so a save runs this at most once per fork; the fork read, the prune, and the
        device-set check (``load_fork_lines``) run it each time until then. On a canvas of
        hundreds of lines it is most of the fork read's time (measured 2026-12-23, SQLite,
        one switch, 400 lines: 514 ms, against 41 ms once the paths are stored)."""
        adjacency: dict[uuid.UUID, list[tuple[uuid.UUID, str, str, str | None]]] = {}
        for da, pa, db_dev, pb, edge_key in self.old_rows:
            if (da, pa, db_dev, pb) not in phys_index:
                continue
            adjacency.setdefault(da, []).append((db_dev, pa, pb, edge_key))
            adjacency.setdefault(db_dev, []).append((da, pb, pa, edge_key))
        named = frozenset().union(*self.previous_links.values())
        by_link: dict[tuple, tuple[Hop, ...] | None] = {}
        out: list[list[PathHop] | None] = []
        for info in edge_infos:
            if info is None:
                out.append(None)
                continue
            source, target, source_port, target_port, _edge_key = info
            key = link_identity(source, target, source_port, target_port)
            own = self.previous_links.get(key)
            if own is None or source == target:
                out.append(None)
                continue
            if key not in by_link:
                (first_device, first_port), (second_device, second_port) = key
                path = _cheapest_own_path(
                    adjacency,
                    uuid.UUID(first_device),
                    first_port or None,
                    uuid.UUID(second_device),
                    second_port or None,
                    own,
                    named,
                )
                by_link[key] = _hops_of(path) if path else None
            hops = by_link[key]
            out.append(_edge_path(hops, info, key) if hops else None)
        return out

    async def choose(
        self,
        graph: dict,
        info: tuple,
        pair: frozenset,
        pair_of_cable: dict[tuple, set[frozenset]],
        *,
        avoid_held: bool,
    ) -> list[PathHop] | None:
        """``choose_path`` for one new link of this fork (BB-PATH-1, BB-PATH-3).

        Skips a cable with an end in ``held`` when ``avoid_held``, and a cable with a
        Layer 1 switch end that a link between another device pair of this fork
        already uses. Inventory is asked only once a chosen path shares a cable with
        another pair, and then for every device of ``graph`` whose type is not yet
        known, in one round (batches of ``INVENTORY_BATCH_MAX_IDS``), so later choices
        on the same context ask nothing. The choice runs again each time such a cable
        turns out to have a Layer 1 switch end. Raises ``DeviceTypesUnavailable`` when
        inventory cannot answer.
        """
        source, target, source_port, target_port, _edge_key = info
        held = self.held

        def excluded(u, lp, v, rp) -> bool:
            if avoid_held and ((u, lp) in held or (v, rp) in held):
                return True
            key = _cable_key(u, lp, v, rp)
            return key in self.layer1_cables and bool(pair_of_cable.get(key, set()) - {pair})

        while True:
            path = await asyncio.to_thread(
                choose_path,
                graph,
                source,
                target,
                source_port=source_port,
                target_port=target_port,
                excluded=excluded,
            )
            if path is None:
                return None
            crossing = [
                (first.device_id, first.port_out, second.device_id, second.port_in)
                for first, second in zip(path, path[1:])
                if pair_of_cable.get(
                    _cable_key(first.device_id, first.port_out, second.device_id, second.port_in),
                    set(),
                )
                - {pair}
            ]
            if not crossing:
                return path
            ends = {d for da, _, db_dev, _ in crossing for d in (da, db_dev)}
            if ends - set(self.device_types):
                # The first crossing asks for every device of the graph at once (in
                # batches of INVENTORY_BATCH_MAX_IDS), so a canvas whose pairs meet costs
                # one round of inventory calls, not one call per link (review F1).
                unknown = sorted((ends | set(graph)) - set(self.device_types), key=str)
                answer = await fetch_device_types(unknown)
                for device_id in unknown:
                    self.device_types[device_id] = answer.get(device_id, "")
            # Each round adds at least one cable to layer1_cables or returns, so the
            # loop ends after at most one round per cable of the graph.
            learned = False
            for da, pa, db_dev, pb in crossing:
                key = _cable_key(da, pa, db_dev, pb)
                if key in self.layer1_cables:
                    continue
                if LAYER_1_SWITCH in (self.device_types[da], self.device_types[db_dev]):
                    self.layer1_cables.add(key)
                    learned = True
            if not learned:
                return path


def _cheapest_own_path(
    adjacency: dict[uuid.UUID, list[tuple[uuid.UUID, str, str, str | None]]],
    source: uuid.UUID,
    source_port: str | None,
    target: uuid.UUID,
    target_port: str | None,
    own: frozenset[str],
    named: frozenset[str],
) -> list[PathHop] | None:
    """The cheapest path over ``adjacency`` (see ``legacy_kept_paths``), or None.
    ``named`` is every edge id of the last saved canvas."""
    if source not in adjacency or target not in adjacency:
        return None

    def weight(edge_key: str | None) -> int:
        if edge_key is None or edge_key in own:
            return 1
        return _FOREIGN_ROW_COST if edge_key in named else _STALE_ROW_COST

    def usable(u, lp, v, rp) -> bool:
        if u == target or v == source:
            return False
        if u == source and source_port is not None and lp != source_port:
            return False
        return not (v == target and target_port is not None and rp != target_port)

    to_target: dict[uuid.UUID, int] = {target: 0}
    settled: set[uuid.UUID] = set()
    heap: list[tuple[int, str, uuid.UUID]] = [(0, str(target), target)]
    while heap:
        cost, _, current = heapq.heappop(heap)
        if current in settled:
            continue
        settled.add(current)
        if current == source:
            break
        for neighbor, local_port, remote_port, edge_key in adjacency.get(current, []):
            # The wire leaves `neighbor` on remote_port and enters `current` on local_port.
            if neighbor in settled or not usable(neighbor, remote_port, current, local_port):
                continue
            candidate = cost + weight(edge_key)
            if candidate < to_target.get(neighbor, candidate + 1):
                to_target[neighbor] = candidate
                heapq.heappush(heap, (candidate, str(neighbor), neighbor))
    if source not in settled:
        return None
    # Every device on a cheapest path is closer to the target than the source is, so
    # it was settled before the search stopped: its cost is final.
    hops: list[PathHop] = []
    current, port_in = source, None
    while current != target:
        best = None
        for neighbor, local_port, remote_port, edge_key in adjacency.get(current, []):
            if neighbor not in settled or not usable(current, local_port, neighbor, remote_port):
                continue
            if to_target[neighbor] + weight(edge_key) != to_target[current]:
                continue
            candidate = (local_port, remote_port, str(neighbor), neighbor)
            if best is None or candidate[:3] < best[:3]:
                best = candidate
        if best is None:
            return None
        hops.append(PathHop(device_id=current, port_in=port_in, port_out=best[0]))
        current, port_in = best[3], best[1]
    hops.append(PathHop(device_id=target, port_in=port_in, port_out=None))
    return hops


async def load_fork_path_context(
    db: AsyncSession,
    fork_id: uuid.UUID,
    graph_devices: set[uuid.UUID],
) -> ForkPathContext:
    """Read what path choice needs for one fork (see ``ForkPathContext``), taking no
    lock. ``graph_devices`` bounds the read of other forks' wires to the devices the
    canvas's cabling component holds."""
    held: set[tuple[uuid.UUID, str]] = set()
    if graph_devices:
        rows = (
            await db.execute(
                select(
                    ForkConnection.device_a_id,
                    ForkConnection.port_a,
                    ForkConnection.device_b_id,
                    ForkConnection.port_b,
                )
                .join(ReservationFork, ForkConnection.fork_id == ReservationFork.id)
                .where(
                    ReservationFork.id != fork_id,
                    ReservationFork.status == ForkStatus_ACTIVE,
                    or_(
                        ForkConnection.device_a_id.in_(graph_devices),
                        ForkConnection.device_b_id.in_(graph_devices),
                    ),
                )
            )
        ).all()
        for da, pa, db_dev, pb in rows:
            held.add((da, pa))
            held.add((db_dev, pb))
        held -= await shared_ports_among(db, held)

    own_rows = (
        (await db.execute(select(ForkConnection).where(ForkConnection.fork_id == fork_id)))
        .scalars()
        .all()
    )
    latest = (
        await db.execute(
            select(ForkVersion.canvas_data, ForkVersion.link_paths)
            .where(ForkVersion.fork_id == fork_id)
            .order_by(ForkVersion.version_number.desc())
            .limit(1)
        )
    ).one_or_none()
    old_identities = frozenset(_row_identity(row) for row in own_rows)
    if latest is None:
        return ForkPathContext(fork_id=fork_id, held=frozenset(held), old_identities=old_identities)
    link_paths = link_paths_from_json(latest.link_paths)
    if link_paths is not None:
        return ForkPathContext(
            fork_id=fork_id,
            held=frozenset(held),
            old_identities=old_identities,
            link_paths=link_paths,
        )

    previous = await readable_canvas_or_none(
        latest.canvas_data, kind="fork_version", row_id=fork_id
    )
    return ForkPathContext(
        fork_id=fork_id,
        held=frozenset(held),
        old_identities=old_identities,
        link_paths=None,
        old_rows=_rows_with_ids(own_rows),
        previous_links=_ids_by_line(device_lines(previous)),
    )


def _rows_with_ids(rows) -> tuple[tuple[uuid.UUID, str, uuid.UUID, str, str | None], ...]:
    return tuple((r.device_a_id, r.port_a, r.device_b_id, r.port_b, r.edge_key) for r in rows)


def _ids_by_line(lines: list[tuple[int, tuple]]) -> dict[tuple, frozenset[str]]:
    """Every edge id each line of a canvas is drawn with (empty for one drawn with none)."""
    ids: dict[tuple, set[str]] = {}
    for _idx, info in lines:
        of_line = ids.setdefault(link_identity(*info[:4]), set())
        if info[4] is not None:
            of_line.add(info[4])
    return {identity: frozenset(of_line) for identity, of_line in ids.items()}


@dataclass(frozen=True)
class ForkLines:
    """Which line each wiring row of a fork serves (issue #2283, TOPO-FORK-27).

    A row and a line are matched by the line's identity (``link_identity``) through
    ``paths``, the cables each wired line of the latest saved version runs over, never
    by the row's stored ``edge_key``: the editor gives a line that is drawn again a new
    id, and a row written before #2283 kept the old one. ``paths`` is the version's own
    ``link_paths``; for a version that stored none it is read from the rows once, the way
    path choice reads it (``ForkPathContext.legacy_kept_paths``, the only use of the
    stored ids); None when that version holds no canvas that can be read either.
    """

    lines: tuple[tuple[int, tuple], ...]
    paths: dict[tuple, tuple[Hop, ...]] | None

    def cables_of(self, identities) -> set[tuple]:
        """The connection identities on the paths of the given lines."""
        return {
            connection_identity(*hop, "L1")
            for identity in identities
            for hop in (self.paths or {}).get(identity, ())
        }

    def key_by_cable(self) -> dict[tuple, str]:
        """The key of the line each cable serves, by connection identity. A cable two
        lines share goes to the first in canvas order, as the resolver records it."""
        keys = line_keys(list(self.lines))
        out: dict[tuple, str] = {}
        for identity in [*keys, *sorted(set(self.paths or {}) - set(keys))]:
            for hop in (self.paths or {}).get(identity, ()):
                out.setdefault(
                    connection_identity(*hop, "L1"), keys.get(identity) or _made_line_key(identity)
                )
        return out

    def key_of(self, row: ForkConnection, keys: dict[tuple, str]) -> str | None:
        """The key ``row`` has now: its line's, or the stored one when no line is known."""
        return keys.get(_row_identity(row), row.edge_key)


async def load_fork_lines(
    canvas: dict | None, stored_link_paths, rows: list[ForkConnection]
) -> ForkLines:
    """``ForkLines`` of a fork whose latest version holds ``stored_link_paths`` and
    ``canvas``: None when it holds none, or one that failed the shape check. Without a
    canvas and without stored paths no line is known, which is not the same as a canvas
    with no lines (issue #2283)."""
    lines = device_lines(canvas)
    paths = link_paths_from_json(stored_link_paths)
    if paths is None and canvas is not None:
        context = ForkPathContext(
            fork_id=None,
            held=frozenset(),
            old_identities=frozenset(),
            link_paths=None,
            old_rows=_rows_with_ids(rows),
            previous_links=_ids_by_line(lines),
        )
        cables = {
            end
            for da, pa, db_dev, pb, _edge_key in context.old_rows
            for end in ((da, pa, db_dev, pb), (db_dev, pb, da, pa))
        }
        found = await asyncio.to_thread(
            context.legacy_kept_paths, [info for _idx, info in lines], cables
        )
        paths = {}
        for (_idx, info), path in zip(lines, found):
            if path is not None:
                identity = link_identity(*info[:4])
                paths.setdefault(identity, _link_hops(path, info, identity))
    return ForkLines(lines=tuple(lines), paths=paths)


async def resolve_canvas_wiring(
    db: AsyncSession,
    canvas: dict | None,
    *,
    graph: dict[uuid.UUID, list[tuple[uuid.UUID, str, str]]] | None = None,
    context: "ForkPathContext | None" = None,
    unavailable_detail: str | dict[str, str] = DEVICE_TYPES_UNAVAILABLE_DETAIL,
) -> CanvasWiringResolution:
    """Resolve a canvas's committed edges to intended physical wiring (WireSpecs).

    ``graph`` (S11 review fix, round 2) lets a caller that already built the
    adjacency graph for this canvas (``validate_canvas_edges``, inside
    ``run_full_topology_validation``) hand it in instead of paying for a second
    ``build_adjacency_graph`` load; when omitted, this function builds its own,
    unchanged from before.

    The shared resolver behind both fork-on-activation snapshotting and save-reconcile
    (issue #25 P3a). For each committed (non-proposal) canvas edge between two
    resolvable devices it picks one shortest physical path (``choose_path``, a fixed
    order among equal paths, BB-PATH-4) and records every hop as an L1
    WireSpec carrying its backing physical connection id. Multi-hop paths (an
    off-canvas patch panel between the endpoints) yield one WireSpec per cable, and two
    edges sharing a hop de-duplicate on its ``connection_identity``, whichever way each
    crosses it, so the same cable is not emitted twice.

    Port-aware resolution (issue #531): when an edge carries
    ``data.source_port_name``/``data.target_port_name`` (the multi-port wiring dialog,
    PR #530; empty string is treated as absent), the path search is constrained to
    leave the source device on that exact port and arrive at the target device on that
    exact port, so N canvas edges between the same device pair with distinct ports
    resolve to N distinct hop sets instead of the second-and-later edges hitting
    ``seen`` and contributing nothing. An edge with no port data keeps today's
    unconstrained device-pair search (older exports, bulk import, the /api/v1 facade).
    An edge whose constrained search finds no path contributes nothing for that edge
    and is logged at INFO; it NEVER falls back to the unconstrained device-pair search,
    since a fallback would silently wire different ports than the user chose. Such an
    edge is returned in ``constrained_edges_skipped`` (issue #1007) so the save can
    name it; an unconstrained edge with no path is not listed there (validation
    reports it as ``no_path``). Layer is deliberately not read from the canvas here;
    see the module docstring.

    ``context`` (ADR 0019 phase 1) is the fork's ``ForkPathContext`` when a fork is
    saved or activated: links the fork already wires keep their path (BB-PATH-2), new
    links go around the exclusive ports other active forks hold (BB-PATH-1) and, within
    the fork, around a Layer 1 cable another device pair uses (BB-PATH-3). Validation
    passes ``ForkPathContext.blind()``, which holds nothing and keeps nothing, so it
    places links as such an activation would and stays blind to claims. Without a
    context only the fixed order applies, and all choices are made in one
    worker-thread hop. A BB-PATH-3 type read that inventory cannot answer is 503 with
    ``unavailable_detail``. The answer carries each placed link's path
    (``link_paths``) and, with a context, the edges BB-PATH-3 left with no path
    (``unwireable_edges``); such an edge is not listed in ``constrained_edges_skipped``.

    Network element edges (ADR 0012 phase 1, issue #22): every edge is classified via
    the shared ``classify_element_edge`` helper BEFORE the generic unresolvable-endpoint
    check below, so only the edges ``validate_canvas_edges`` would accept as a valid
    attachment (classification ``"attachment"``) are counted in the returned
    ``element_attachments_skipped``. An element edge the validator would reject
    (``"element_to_element"`` or ``"element_edge_no_port"``) falls through to the
    existing silent ``continue``, uncounted, same as a genuinely broken non-element
    edge. An element edge never becomes a hop (decision 2): none of the three element
    classifications contribute a WireSpec.
    """
    if not canvas:
        return CanvasWiringResolution(specs=[])
    edges = canvas.get("edges") or []
    if not edges:
        return CanvasWiringResolution(specs=[])

    node_to_device = node_to_device_map(canvas)
    if graph is None:
        graph = await build_adjacency_graph(db, device_ids=set(node_to_device.values()))

    component_devices = set(graph.keys())
    if component_devices:
        phys_rows = (
            await db.execute(
                select(
                    Connection.id,
                    Connection.device_a_id,
                    Connection.port_a,
                    Connection.device_b_id,
                    Connection.port_b,
                ).where(
                    or_(
                        Connection.device_a_id.in_(component_devices),
                        Connection.device_b_id.in_(component_devices),
                    )
                )
            )
        ).all()
    else:
        phys_rows = []
    phys_index: dict[tuple[uuid.UUID, str, uuid.UUID, str], uuid.UUID] = {}
    for conn_id, da, pa, db_dev, pb in phys_rows:
        phys_index[(da, pa, db_dev, pb)] = conn_id
        phys_index[(db_dev, pb, da, pa)] = conn_id

    specs: list[WireSpec] = []
    seen: set[tuple] = set()
    constrained_edges_skipped: list[SkippedConstrainedEdge] = []

    # First pass: the lines that ask for wiring (``device_lines``), without choosing any
    # path yet. `edge_infos` is positional (one slot per edge in `edges`, None meaning
    # "not resolvable, skip"), so the hop-building pass walks `edges` in their original
    # order whatever order the paths were chosen in. An element edge the validator
    # rejects takes the same silent, uncounted skip a genuinely broken edge takes.
    edge_infos: list[tuple[uuid.UUID, uuid.UUID, str | None, str | None, str | None] | None] = [
        None
    ] * len(edges)
    lines = device_lines(canvas)
    for idx, info in lines:
        edge_infos[idx] = info
    # Carried onto every hop a line resolves to so the consumer can group them (issue
    # #345 P3b). A hop two lines share de-duplicates on ``seen`` below, so it keeps the
    # key of whichever line claimed it first.
    keys = line_keys(lines)
    node_to_element = node_to_element_map(canvas)
    element_attachments_skipped = sum(
        not (edge.get("data") or {}).get("isProposal")
        and classify_element_edge(edge, node_to_device, node_to_element) == "attachment"
        for edge in edges
    )

    # Second pass. A link (BB-PATH-2) is its two devices and its chosen ports. With
    # a fork's context, the links the fork already wires keep their present path
    # while it is valid, and are placed first so a new link goes around them; every
    # other edge then gets ``choose_path`` in canvas order, skipping the exclusive
    # ports other active forks hold (BB-PATH-1) and, within the fork, a cable with a
    # Layer 1 switch end that a link between another device pair already uses
    # (BB-PATH-3). An edge left with no path that has one when BB-PATH-3 is set
    # aside is unwireable.
    chosen: list[list[PathHop] | None] = [None] * len(edges)
    pair_of_cable: dict[tuple, set[frozenset]] = {}
    link_paths: dict[tuple, tuple[Hop, ...]] = {}
    unwireable: list[UnwireableEdge] = []

    def _record(path: list[PathHop], info: tuple) -> None:
        pair = frozenset((info[0], info[1]))
        for first, second in zip(path, path[1:]):
            pair_of_cable.setdefault(
                _cable_key(first.device_id, first.port_out, second.device_id, second.port_in),
                set(),
            ).add(pair)
        key = link_identity(info[0], info[1], info[2], info[3])
        if len(path) > 1:
            link_paths.setdefault(key, _link_hops(path, info, key))

    if context is not None:
        if context.link_paths is not None:
            kept = [
                None if info is None else context.recorded_path(info, phys_index)
                for info in edge_infos
            ]
        else:
            kept = await asyncio.to_thread(context.legacy_kept_paths, edge_infos, phys_index)
        for idx, info in enumerate(edge_infos):
            if info is not None and kept[idx] is not None:
                chosen[idx] = kept[idx]
                _record(kept[idx], info)
    else:
        # No fork: every edge's choice is independent of the others, so the whole
        # canvas is chosen in one worker-thread hop, off the event loop.
        def _choose_all() -> list[list[PathHop] | None]:
            return [
                None
                if info is None
                else choose_path(graph, info[0], info[1], source_port=info[2], target_port=info[3])
                for info in edge_infos
            ]

        chosen = await asyncio.to_thread(_choose_all)
        for idx, info in enumerate(edge_infos):
            if info is not None and chosen[idx] is not None:
                _record(chosen[idx], info)

    for idx, info in enumerate(edge_infos):
        if context is None or info is None or chosen[idx] is not None:
            continue
        source_device, target_device, source_port, target_port, _edge_key = info
        pair = frozenset((source_device, target_device))
        try:
            chosen[idx] = await context.choose(
                graph, info, pair, pair_of_cable, avoid_held=True
            ) or await context.choose(graph, info, pair, pair_of_cable, avoid_held=False)
        except DeviceTypesUnavailable as exc:
            logger.warning("path_choice_device_types_unavailable", extra={"reason": str(exc)})
            raise HTTPException(status_code=503, detail=unavailable_detail) from None
        if chosen[idx] is not None:
            _record(chosen[idx], info)
            continue
        if (
            await asyncio.to_thread(
                choose_path,
                graph,
                source_device,
                target_device,
                source_port=source_port,
                target_port=target_port,
            )
            is not None
        ):
            unwireable.append(
                UnwireableEdge(
                    index=idx,
                    edge_id=str(edges[idx].get("id") or ""),
                    source_device_id=source_device,
                    target_device_id=target_device,
                    layer=(edges[idx].get("data") or {}).get("layer"),
                )
            )
    unwireable_indices = {edge.index for edge in unwireable}

    for idx, edge in enumerate(edges):
        info = edge_infos[idx]
        if info is None:
            continue
        source_device, target_device, source_port, target_port, edge_id = info
        path = chosen[idx]
        if path is None:
            if idx in unwireable_indices:
                continue
            if source_port is not None or target_port is not None:
                logger.info(
                    "resolve_canvas_wiring: unresolvable port-constrained edge "
                    "edge_id=%s source_device=%s source_port=%s target_device=%s "
                    "target_port=%s",
                    edge.get("id"),
                    source_device,
                    source_port,
                    target_device,
                    target_port,
                )
                constrained_edges_skipped.append(
                    SkippedConstrainedEdge(
                        edge_id=edge_id,
                        source_device_id=source_device,
                        target_device_id=target_device,
                        source_port_name=source_port,
                        target_port_name=target_port,
                    )
                )
            continue

        edge_key = keys[link_identity(*info[:4])]
        for first, second in zip(path, path[1:]):
            da = first.device_id
            pa = first.port_out
            db_dev = second.device_id
            pb = second.port_in
            if pa is None or pb is None:
                continue
            identity = connection_identity(da, pa, db_dev, pb, "L1")
            if identity in seen:
                continue
            seen.add(identity)
            specs.append(
                WireSpec(
                    device_a_id=da,
                    port_a=pa,
                    device_b_id=db_dev,
                    port_b=pb,
                    layer="L1",
                    physical_connection_id=phys_index.get((da, pa, db_dev, pb)),
                    edge_key=edge_key,
                )
            )

    if element_attachments_skipped:
        logger.debug(
            "resolve_canvas_wiring: skipped %d network element attachment edge(s), "
            "no hop emitted for any of them",
            element_attachments_skipped,
        )
    return CanvasWiringResolution(
        specs=specs,
        element_attachments_skipped=element_attachments_skipped,
        constrained_edges_skipped=tuple(constrained_edges_skipped),
        link_paths=link_paths,
        unwireable_edges=tuple(unwireable),
    )


async def load_fork_path_inputs(
    db: AsyncSession, fork_id: uuid.UUID, canvas: dict | None
) -> tuple[dict, ForkPathContext]:
    """The cabling graph of the canvas's devices and the fork's ``ForkPathContext``
    over it, the inputs of path choice for a save or an activation. Takes no lock."""
    node_to_device = node_to_device_map(canvas) if canvas else {}
    graph = await build_adjacency_graph(db, device_ids=set(node_to_device.values()))
    return graph, await load_fork_path_context(db, fork_id, set(graph))


def connection_identity(
    device_a_id: uuid.UUID,
    port_a: str,
    device_b_id: uuid.UUID,
    port_b: str,
    layer: str,
) -> tuple[str, str, str, str, str]:
    """Canonical identity of a connection (ADR 0001 lines 233-239).

    The two ``(device, port)`` endpoints are sorted to a canonical order so that a
    wire and its reverse collapse to one identity, then combined with the layer. Two
    connections are the same iff their identities are equal; ``physical_connection_id``
    is deliberately excluded (a wire re-resolved over a different physical row is still
    the same lease wire).
    """
    a = (str(device_a_id), port_a)
    b = (str(device_b_id), port_b)
    lo, hi = sorted((a, b))
    return (lo[0], lo[1], hi[0], hi[1], layer)


def _spec_from_row(row: ForkConnection) -> WireSpec:
    """A stored wire as a plain spec, which can still be read once its row is gone."""
    return WireSpec(
        device_a_id=row.device_a_id,
        port_a=row.port_a,
        device_b_id=row.device_b_id,
        port_b=row.port_b,
        layer=row.layer,
        physical_connection_id=row.physical_connection_id,
        edge_key=row.edge_key,
    )


def _row_identity(row: ForkConnection) -> tuple[str, str, str, str, str]:
    return connection_identity(row.device_a_id, row.port_a, row.device_b_id, row.port_b, row.layer)


def _spec_identity(spec: WireSpec) -> tuple[str, str, str, str, str]:
    return connection_identity(
        spec.device_a_id, spec.port_a, spec.device_b_id, spec.port_b, spec.layer
    )


_K = TypeVar("_K")
_Old = TypeVar("_Old")
_New = TypeVar("_New")


def reconcile_by_identity(
    old_rows: list[_Old],
    new_items: list[_New],
    old_key: Callable[[_Old], _K],
    new_key: Callable[[_New], _K],
) -> tuple[list[_Old], list[_New], int]:
    """Generic release-before-build set arithmetic keyed by an arbitrary identity
    (R8 review fix on 2ade362c): both ``reconcile_connection_sets`` (wiring) and
    ``reconcile_l3_route_sets`` (routing intent) are "diff two collections by
    identity, delete what left, insert what arrived, leave the intersection
    untouched", so this is the one implementation both build on.

    Returns ``(to_release, to_build, unchanged_count)``. ``to_release`` are the old
    rows whose identity is absent from the new set (deleted first); ``to_build``
    are the new items whose identity is absent from the old set (inserted second);
    ``unchanged_count`` is the size of the intersection, left untouched. An item
    that "moves" (its identity changes while something about it stays recognizably
    the same to a caller) has its old identity in ``to_release`` and its new
    identity in ``to_build``, never an in-place mutation. Both output lists are
    sorted by the string form of their identity key, so two runs over the same
    input produce ``to_release``/``to_build`` in the same order.
    """
    old_map: dict[_K, _Old] = {old_key(row): row for row in old_rows}
    new_map: dict[_K, _New] = {new_key(item): item for item in new_items}
    old_keys = set(old_map)
    new_keys = set(new_map)
    to_release = [old_map[k] for k in sorted(old_keys - new_keys, key=str)]
    to_build = [new_map[k] for k in sorted(new_keys - old_keys, key=str)]
    unchanged_count = len(old_keys & new_keys)
    return to_release, to_build, unchanged_count


def reconcile_connection_sets(
    old_rows: list[ForkConnection],
    new_specs: list[WireSpec],
) -> tuple[list[ForkConnection], list[WireSpec], int]:
    """Pure release-before-build set arithmetic keyed by canonical identity.

    Returns ``(to_release_rows, to_build_specs, unchanged_count)``. ``to_release`` are
    the existing rows whose identity is absent from the new set (deleted first);
    ``to_build`` are the new specs whose identity is absent from the old set (inserted
    second); ``unchanged`` is the intersection, whose cables stay as they are (the save
    writes each one's present line key on its row). A wire that moves
    (ports or layer) has its old identity in ``to_release`` and its new identity in
    ``to_build``, so the move is a release plus a build across the same physical port
    pair, never an in-place mutation.
    """
    return reconcile_by_identity(old_rows, new_specs, _row_identity, _spec_identity)


def wired_ports_from_specs(specs: list[WireSpec]) -> dict[uuid.UUID, set[str]]:
    """Every resolved hop's port, grouped by the device that owns it (ADR 0014
    addendum X-K, issue #756).

    The interface-level attachment check is defined against this map the same way
    the switch-level one is defined against ``touched_devices_from_specs``: port
    constraints honored, transit devices included, and both ends of every hop
    contributing. A device's entry is exactly the set of ITS OWN port names that
    carry a hop, which is what a physical interface's declared ``port`` (X-J) is
    checked against.
    """
    ports: dict[uuid.UUID, set[str]] = {}
    for spec in specs:
        ports.setdefault(spec.device_a_id, set()).add(spec.port_a)
        ports.setdefault(spec.device_b_id, set()).add(spec.port_b)
    return ports


def touched_devices_from_specs(specs: list[WireSpec]) -> set[uuid.UUID]:
    """Both endpoints of every resolved hop (R2 review fix on 2ade362c).

    The L3 pass's "unattached" check is defined against this set, not against the
    edge-validation pass's own BFS: port constraints are honored (a port-
    constrained edge whose port has no cable resolves to no hop and so touches
    nothing) and transit devices on a multi-hop resolved path are included (they
    are never themselves an edge endpoint, but the resolved wiring genuinely
    reaches them).

    Derived from ``wired_ports_from_specs`` (X-K) rather than iterating the specs
    a second time: a device is touched iff at least one of its ports carries a
    hop, so the two cannot disagree about what "attached" means.
    """
    return set(wired_ports_from_specs(specs))


def l3_intent_changed(
    existing_rows: list[ForkL3Route], intended: dict[uuid.UUID, list[RouteSpec]]
) -> bool:
    """True iff ``intended`` differs from the existing ``ForkL3Route`` rows'
    route-key sets per device (S5 review fix, round 2).

    Used to decide whether the L3 validation pass, and the inventory calls it
    makes, is worth running at all: a wiring-only save whose L3 intent is
    byte-for-byte unchanged from what was already validated and persisted makes
    no inventory call and cannot 503. The consequence (documented in ADR 0014's
    phase 1 review-fixes amendment) is that a switch which loses attachment
    through a wiring-only save is not caught by THIS save; it is caught by the
    next save that actually edits L3 intent, or by execution in phase 3.
    """
    existing_by_device: dict[uuid.UUID, set[str]] = {}
    for row in existing_rows:
        existing_by_device.setdefault(row.device_id, set()).add(row.route_key)
    intended_by_device = {
        device_id: {route.route_key for route in routes} for device_id, routes in intended.items()
    }
    return intended_by_device != existing_by_device


async def gate_l3_intent(
    candidates: list[L3NodeCandidate],
    touched_devices: set[uuid.UUID],
    wired_ports_by_device: dict[uuid.UUID, set[str]],
) -> dict[uuid.UUID, uuid.UUID | None]:
    """Run the L3 validation pass over already-parsed, non-malformed, non-empty
    candidates and refuse with 409 on any real (non-``l3_duplicate_route``,
    S12) ``invalid_routes`` entry (ADR 0014 Decision 5). Returns the per-device
    validated-config-version-id map (S6) on success, for the caller to stamp
    onto the ``ForkL3Route`` rows it builds.

    S10 review fix, round 2: the caller (``routes/forks.py``'s
    ``save_fork_internal``) parses the canvas ONCE via ``l3_intent.walk_l3_nodes``
    and handles both the malformed-shape 422 and the R10 empty-intent
    short-circuit itself, before ever calling this; by the time this runs,
    ``candidates`` is known non-empty and free of malformed entries. S5 review
    fix: the caller also decides (``l3_intent_changed``) whether this is worth
    calling at all, so a wiring-only save with unchanged L3 intent never reaches
    here and makes no inventory call.

    Callers must call this BEFORE taking the fork row's ``FOR UPDATE`` lock
    (R3): it makes inventory HTTP calls and must never run while any lock is
    held, nor repeat on a version-race retry.

    ``wired_ports_by_device`` (ADR 0014 addendum X-K, issue #756) rides along
    from the same resolution as ``touched_devices`` and is likewise required:
    the save gate is one of the two places that judge a route's interface
    against the wiring actually in hand.
    """
    result = await validate_canvas_l3(candidates, [], touched_devices, wired_ports_by_device)
    real_invalid = [route for route in result.invalid_routes if route_causes_invalid(route)]
    if not real_invalid:
        return result.validated_config_version_ids
    raise HTTPException(
        status_code=409,
        detail={
            "error": "l3_intent_invalid",
            "invalid_routes": [route.model_dump() for route in result.invalid_routes],
        },
    )


def _l3_row_identity(row: ForkL3Route) -> tuple[uuid.UUID, str]:
    return row.device_id, row.route_key


def _l3_item_identity(item: tuple[uuid.UUID, RouteSpec]) -> tuple[uuid.UUID, str]:
    device_id, route = item
    return device_id, route.route_key


def l3_row_from_spec(
    fork_id: uuid.UUID,
    device_id: uuid.UUID,
    route: RouteSpec,
    created_by: str,
    validated_config_version_id: uuid.UUID | None = None,
) -> ForkL3Route:
    """Build one ``ForkL3Route`` row from a parsed route (R8 review fix on
    2ade362c): the one place both write paths (``save_fork``'s reconcile and
    ``fork_service.create_fork``'s insert loop) construct this row, so the two
    can never drift on which fields it carries. ``validated_config_version_id``
    (S6 review fix, round 2) is the inventory config version the save-time L3
    validation pass actually judged this route against; left ``None`` (its
    default) by ``fork_service.create_fork``'s tolerant path, which never
    validates."""
    return ForkL3Route(
        fork_id=fork_id,
        device_id=device_id,
        destination=route.destination,
        next_hop=route.next_hop,
        interface=route.interface,
        virtual_router=route.virtual_router,
        route_key=route.route_key,
        validated_config_version_id=validated_config_version_id,
        created_by=created_by,
    )


def reconcile_l3_route_sets(
    old_rows: list[ForkL3Route],
    intended: dict[uuid.UUID, list[RouteSpec]],
) -> tuple[list[ForkL3Route], list[tuple[uuid.UUID, RouteSpec]], int]:
    """Pure set arithmetic for the L3 route reconcile, keyed by (device_id, route_key).

    ``intended`` is ``parse_l3_intent``'s return shape. Returns ``(to_release_rows,
    to_build, unchanged_count)`` where ``to_build`` is a list of ``(device_id,
    RouteSpec)`` pairs, mirroring ``reconcile_connection_sets``'s release-before
    -build shape exactly (both now built on ``reconcile_by_identity``).
    """
    new_items: list[tuple[uuid.UUID, RouteSpec]] = [
        (device_id, route) for device_id, routes in intended.items() for route in routes
    ]
    return reconcile_by_identity(old_rows, new_items, _l3_row_identity, _l3_item_identity)


async def lock_port_keys(db: AsyncSession, ports) -> None:
    """Take the ``forkport:<device_id>:<port>`` advisory key of every given port,
    distinct and sorted, so every writer that takes more than one takes them in one
    order (no deadlock). Transaction-scoped; a no-op on SQLite. Shared by
    ``lock_port_claims`` and the sharing change (BB-PATH-6)."""
    keys = {f"forkport:{device_id}:{port}" for device_id, port in ports}
    for key in sorted(keys):
        await advisory_lock.xact_lock(db, advisory_lock.advisory_key_from_string(key))


async def lock_port_claims(db: AsyncSession, to_build: list[WireSpec]) -> None:
    """Acquire transaction-scoped Postgres advisory locks over every ``to_build``
    wire's physical ``(device_id, port)`` endpoints, immediately before
    ``assert_no_port_claims`` (ADR 0006 Decision 4 amendment, issue #721).

    Closes the write-skew window a plain SELECT claim check cannot: two concurrent
    writers (two saves, or a save racing an activation snapshot) each see no
    conflict against the other's uncommitted rows under Postgres READ COMMITTED.
    The lock serializes them instead: the second caller blocks here until the first
    caller's transaction commits or rolls back, so its own claim-check SELECT then
    reads the winner's committed rows and 409s correctly. Keyed by the canonical
    string ``f"forkport:{device_id}:{port}"``, sorted before acquisition (stable
    ordering avoids deadlocks between two writers claiming overlapping port sets in
    different orders) and hashed via ``advisory_key_from_string``, the exact idiom
    reservations' ``_acquire_device_locks`` uses, so both call sites derive the same
    lock key for the same physical port. Transaction-scoped: auto-releases on the
    caller's next commit or rollback, no explicit unlock. No-op on SQLite
    (``xact_lock``'s own dialect gate; the unit suite runs in-memory with no
    advisory-lock support).

    The ends of a shared connection are locked too, though they are never claimed
    (BB-PATH-6): a change to a connection's sharing takes the same keys before it
    counts forks, so it and a save that adds the link cannot both pass.
    """
    if not to_build:
        return
    await lock_port_keys(
        db,
        [(spec.device_a_id, spec.port_a) for spec in to_build]
        + [(spec.device_b_id, spec.port_b) for spec in to_build],
    )


async def shared_ports_among(
    db: AsyncSession, ports: set[tuple[uuid.UUID, str]]
) -> set[tuple[uuid.UUID, str]]:
    """The given ports that are an end of a `shared` connection (BB-SHARE-1). Read
    fresh, so a caller that holds the ports' keys sees the committed sharing."""
    if not ports:
        return set()
    devices = {device for device, _ in ports}
    rows = (
        await db.execute(
            select(
                Connection.device_a_id,
                Connection.port_a,
                Connection.device_b_id,
                Connection.port_b,
            ).where(
                Connection.sharing == SHARING_SHARED,
                or_(Connection.device_a_id.in_(devices), Connection.device_b_id.in_(devices)),
            )
        )
    ).all()
    found: set[tuple[uuid.UUID, str]] = set()
    for da, pa, db_dev, pb in rows:
        for end in ((da, pa), (db_dev, pb)):
            if end in ports:
                found.add(end)
    return found


async def assert_no_port_claims(
    db: AsyncSession,
    fork_id: uuid.UUID,
    to_build: list[WireSpec],
) -> None:
    """Cross-reservation port-claim enforcement (ADR 0006 Decision 4).

    A claim is a physical ``(device_id, port)`` endpoint held by another fork whose
    parent reservation is ACTIVE. If any endpoint of a ``to_build`` wire is already
    claimed, the save is refused with 409 naming every blocking reservation and port;
    the fork is left unchanged. ARCHIVED forks never block (their wiring is history,
    not a claim), and the fork's own rows are excluded. Re-run inside the version-retry
    loop so a save that lost the race sees the winner's committed claims. Callers must
    call ``lock_port_claims`` on the same ``to_build`` immediately before this (issue
    #721): the lock, not this SELECT alone, is what closes the concurrent-writer race.
    Shared with ``fork_service.create_fork``'s activation-time snapshot.

    An endpoint that is an end of a `shared` connection is not claimed and is not
    checked (BB-SHARE-1); the sharing is read after the caller's lock, so a sharing
    change committed before the lock was granted is seen.
    """
    if not to_build:
        return

    claimed: set[tuple[uuid.UUID, str]] = set()
    for spec in to_build:
        claimed.add((spec.device_a_id, spec.port_a))
        claimed.add((spec.device_b_id, spec.port_b))
    # BB-SHARE-1: an end of a shared connection is never claimed.
    claimed -= await shared_ports_among(db, claimed)
    if not claimed:
        return
    claimed_devices = {device for device, _ in claimed}

    rows = (
        await db.execute(
            select(
                ForkConnection.device_a_id,
                ForkConnection.port_a,
                ForkConnection.device_b_id,
                ForkConnection.port_b,
                ReservationFork.reservation_id,
            )
            .join(ReservationFork, ForkConnection.fork_id == ReservationFork.id)
            .where(
                ReservationFork.id != fork_id,
                ReservationFork.status == ForkStatus_ACTIVE,
                or_(
                    ForkConnection.device_a_id.in_(claimed_devices),
                    ForkConnection.device_b_id.in_(claimed_devices),
                ),
            )
        )
    ).all()

    conflicts: set[tuple[str, str, str]] = set()
    for da, pa, db_dev, pb, other_reservation_id in rows:
        for device, port in ((da, pa), (db_dev, pb)):
            if (device, port) in claimed:
                conflicts.add((str(other_reservation_id), str(device), port))

    if conflicts:
        raise HTTPException(
            status_code=409,
            detail={
                "message": ("One or more ports are already claimed by another active reservation"),
                "conflicts": [
                    {"reservation_id": rid, "device_id": device, "port": port}
                    for rid, device, port in sorted(conflicts)
                ],
            },
        )


async def check_claims_after_choice(
    db: AsyncSession,
    fork_id: uuid.UUID,
    to_build: list[WireSpec],
    context: ForkPathContext | None,
) -> None:
    """``assert_no_port_claims``, with BB-PATH-5's restart: a 409 that names a port
    path choice did not see held becomes ``RestartPathChoice`` carrying that 409."""
    try:
        await assert_no_port_claims(db, fork_id, to_build)
    except HTTPException as exc:
        if context is not None and any(
            (uuid.UUID(c["device_id"]), c["port"]) not in context.held
            for c in exc.detail["conflicts"]
        ):
            raise RestartPathChoice(exc) from None
        raise


async def _reconcile_l3_rows(
    db: AsyncSession,
    fork_id: uuid.UUID,
    intended_routes: dict[uuid.UUID, list[RouteSpec]],
    validated_config_version_ids: dict[uuid.UUID, uuid.UUID | None],
    created_by: str,
) -> tuple[int, int]:
    """Make the fork's Layer 3 route rows the ``intended_routes`` (ADR 0014 phase 1,
    issue #34), and return how many were built and how many released.

    A step of ``save_fork``'s ``reconcile()``, after the wiring release/build staging. The
    gate already ran, and ``intended_routes`` was already parsed, once, outside that closure
    (see ``save_fork``'s docstring); this only re-reads the fork's CURRENT ``ForkL3Route``
    rows fresh and reconciles them, so a version-race retry recomputes the delta against
    the winner's committed rows without repeating any inventory call.
    """
    old_l3_rows = (
        (await db.execute(select(ForkL3Route).where(ForkL3Route.fork_id == fork_id)))
        .scalars()
        .all()
    )
    l3_to_release, l3_to_build, _l3_unchanged_count = reconcile_l3_route_sets(
        old_l3_rows, intended_routes
    )
    for row in l3_to_release:
        await db.delete(row)
    await db.flush()
    for device_id, route in l3_to_build:
        db.add(
            l3_row_from_spec(
                fork_id,
                device_id,
                route,
                created_by,
                validated_config_version_ids.get(device_id),
            )
        )
    return len(l3_to_build), len(l3_to_release)


async def save_fork(
    db: AsyncSession,
    fork: ReservationFork,
    canvas_data: dict,
    member_device_ids: set[uuid.UUID],
    wiring_resolution: CanvasWiringResolution,
    intended_routes: dict[uuid.UUID, list[RouteSpec]],
    validated_config_version_ids: dict[uuid.UUID, uuid.UUID | None] | None = None,
    created_by: str = "system",
    context: ForkPathContext | None = None,
    write_order: WriteOrder | None = None,
    apply_by: datetime | None = None,
    device_set_number: int | None = None,
) -> ForkSaveResult:
    """Reconcile a fork's wiring against a submitted canvas and append a version.

    Reconciles and commits under the version-allocation retry loop. The reconcile
    (endpoint-membership check, fresh old-set read, port-claim lock plus check,
    release-before-build staging) runs on the first pass here and re-runs inside
    ``commit_fork_with_new_version``'s reapply hook on every retry, so a lost
    version race recomputes against committed rows and a mid-reconcile failure
    rolls back the whole save (no half-apply, no orphan version). The caller has
    already refused an ARCHIVED fork.

    ``member_device_ids`` is the reservation's device set (D2, the 2026-09-04 fork
    endpoint-membership fix): ``assert_endpoints_are_members`` runs inside
    ``reconcile()`` once the set's number is taken, before the port-claim check, so a
    canvas naming a foreign device is refused with 409 and leaves fork_connections and
    fork_versions untouched.

    ADR 0014 phase 1 (issue #34), restructured by the R3 review fix on 2ade362c:
    ``wiring_resolution`` and ``intended_routes`` are computed and (S5 review fix,
    round 2: ONLY when the intent actually changed) gated by the CALLER
    (``routes/forks.py``'s ``save_fork_internal``), BEFORE the fork row's
    ``FOR UPDATE`` lock is taken, since the gate makes inventory HTTP calls that
    must never run while any lock is held. This function receives both already
    resolved, gated, and parsed: ``reconcile()`` (and its retry reapply) only reads
    the fork's CURRENT ``ForkConnection``/``ForkL3Route`` rows fresh and reconciles
    them against these fixed inputs, so a version-race retry recomputes the delta
    against the winner's committed rows without repeating any inventory call or
    re-resolving the canvas. ``validated_config_version_ids`` (S6 review fix,
    round 2) is stamped onto each built ``ForkL3Route`` row via
    ``l3_row_from_spec``; empty (every built row's column left NULL) when the
    gate never ran, e.g. because S5 found the intent unchanged.

    ``context`` is the ``ForkPathContext`` the wiring was resolved with (BB-PATH-5).
    Given it, ``reconcile()`` raises ``RestartPathChoice`` when the fork's wiring it
    reads differs from the wiring path choice read (another save of this fork
    committed in between), and when the claim check refuses a port that was not held
    when path choice ran (another fork took it in between). The caller rolls back and
    runs path choice again. A refusal on a port that was already held then is today's
    409, raised unchanged.

    ``write_order`` and ``apply_by`` are the save's place among its session's canvases and
    the moment its commit must start by (``fork_write_order``). The mark is raised inside
    ``reconcile()``: a version-race retry rolled it back and gave up the row lock, and a
    newer canvas may have been stored since. ``device_set_number``, the number of the set
    ``member_device_ids`` is, is taken there for the same reason (``fork_device_set``).
    """
    # Capture the id up front: a version-race rollback expires ``fork``, and a later
    # lazy ``fork.id`` read inside the reconcile closure would attempt synchronous IO
    # off the async loop. Setting ``fork.canvas_data`` is a plain attribute write and
    # needs no load.
    fork_id, reservation_id = fork.id, fork.reservation_id
    new_specs = wiring_resolution.specs
    validated_config_version_ids = validated_config_version_ids or {}

    result: dict = {}
    snapshot = ForkVersion(
        fork_id=fork_id, link_paths=link_paths_to_json(wiring_resolution.link_paths)
    )

    async def reconcile() -> None:
        await take_device_set(db, reservation_id, device_set_number)
        assert_endpoints_are_members(canvas_data, member_device_ids)
        await take_turn(db, fork_id, write_order, apply_by)
        # Under the row lock: an instance may have been drawn since the canvas was sent.
        # One that lacks it is refused; one that draws it twice is stored with it once
        # (TOPO-INST-2), and the wiring resolved before, which is by device, stands.
        await require_instances_drawn(db, fork_id, canvas_data, member_device_ids)
        drawn = await draw_instances(db, fork_id, canvas_data, member_device_ids)
        fork.canvas_data = snapshot.canvas_data = drawn
        old_rows = await _fork_connection_rows(db, fork_id)
        if context is not None and (
            frozenset(_row_identity(row) for row in old_rows) != context.old_identities
        ):
            raise RestartPathChoice(
                HTTPException(
                    status_code=409,
                    detail={
                        "error": "fork_wiring_changed",
                        "message": FORK_WIRING_CHANGED_MESSAGE,
                    },
                )
            )
        to_release, to_build, unchanged_count = reconcile_connection_sets(old_rows, new_specs)
        await lock_port_claims(db, to_build)
        await check_claims_after_choice(db, fork_id, to_build, context)

        # Release before build: delete and flush the freed rows first so a moved wire
        # cannot collide with its own prior row on the unique constraint.
        # A cable stored twice, once each way round (an activation wrote that before
        # #2283), goes with both its rows.
        released_ids = {_row_identity(row) for row in to_release}
        present_keys = {_spec_identity(spec): spec.edge_key for spec in new_specs}
        for row in old_rows:
            identity = _row_identity(row)
            if identity in released_ids:
                await db.delete(row)
            else:
                # Issue #2283: a cable the save keeps may serve a line that was drawn
                # again, or another line, and execution groups a line's hops by this key.
                row.edge_key = present_keys[identity]
        await db.flush()
        for spec in to_build:
            db.add(
                ForkConnection(
                    fork_id=fork_id,
                    device_a_id=spec.device_a_id,
                    port_a=spec.port_a,
                    device_b_id=spec.device_b_id,
                    port_b=spec.port_b,
                    layer=spec.layer,
                    physical_connection_id=spec.physical_connection_id,
                    edge_key=spec.edge_key,
                    created_by=created_by,
                )
            )

        # Capture the deltas as plain specs now, while the released rows are still
        # readable (they vanish on commit).
        result["released"] = [_spec_from_row(row) for row in to_release]
        result["built"] = list(to_build)
        result["unchanged_count"] = unchanged_count

        result["l3_routes_built"], result["l3_routes_released"] = await _reconcile_l3_rows(
            db, fork_id, intended_routes, validated_config_version_ids, created_by
        )

    await reconcile()
    # Consume the restore-to-draft marker (issue #622): if the draft being saved was
    # last restored from an earlier version, THIS is the save that finally reconciles
    # it, so this new version is the one that carries restored_from_id, and the
    # fork-row marker is cleared in the same transaction (commit_fork_with_new_version
    # reapplies both fork.canvas_data and this clear together on a version-race
    # retry, so a retry cannot resurrect the pre-clear marker).
    snapshot.restored_from_id = fork.draft_restored_from_id
    fork.draft_restored_from_id = None
    await commit_fork_with_new_version(db, fork, snapshot, reconcile=reconcile, apply_by=apply_by)

    return ForkSaveResult(
        fork_id=fork_id,
        version_number=snapshot.version_number,
        released=result["released"],
        built=result["built"],
        unchanged_count=result["unchanged_count"],
        element_attachments_skipped=wiring_resolution.element_attachments_skipped,
        l3_routes_built=result["l3_routes_built"],
        l3_routes_released=result["l3_routes_released"],
        constrained_edges_skipped=wiring_resolution.constrained_edges_skipped,
    )


def prune_canvas_for_devices(
    canvas: dict | None, removed_ids: set[str]
) -> tuple[dict | None, bool]:
    """Remove the given devices' nodes and incident edges from a canvas.

    Returns ``(pruned_canvas, changed)``. A None or empty canvas prunes to itself."""
    if not canvas:
        return canvas, False
    nodes = canvas.get("nodes") or []
    edges = canvas.get("edges") or []

    def is_removed(node: dict) -> bool:
        try:
            # However the canvas spells the id, as ``node_to_device_map`` reads it.
            device_id = uuid.UUID(((node.get("data") or {}).get("device") or {}).get("id"))
        except (AttributeError, TypeError, ValueError):
            return False
        return str(device_id) in removed_ids

    pruned_node_ids = {node.get("id") for node in nodes if is_removed(node)}
    kept_nodes = [n for n in nodes if not is_removed(n)]
    kept_edges = [e for e in edges if not pruned_node_ids & {e.get("source"), e.get("target")}]
    changed = len(kept_nodes) != len(nodes) or len(kept_edges) != len(edges)
    return {**canvas, "nodes": kept_nodes, "edges": kept_edges}, changed


def _rows_released_by_prune(
    rows: list[ForkConnection], removed: set[str], lines: ForkLines
) -> list[ForkConnection]:
    """Select the fork_connections a device removal releases (issue #459, TOPO-PRUNE-1).

    The intended set is ``fork_connections`` (the last saved wiring) and the lines are
    those of the last SAVED version (``ForkLines``), never the draft canvas. With the
    lines known, a row:

    - stays when its cable serves a line that does not end on a removed device: the
      removed device, if the cable touches it, sits mid-path between devices still held;
    - otherwise releases when its cable serves a line that ends on a removed device
      (every hop of the line, far ones too), or when it touches a removed device.

    With no line known (a version that stored no paths and holds no canvas that can be
    read) a row releases when it touches a removed device, and so does every row that shares
    its stored ``edge_key``.
    """

    def touches(row: ForkConnection) -> bool:
        return str(row.device_a_id) in removed or str(row.device_b_id) in removed

    if lines.paths is None:
        cut = {row.edge_key for row in rows if row.edge_key is not None and touches(row)}
        return [row for row in rows if touches(row) or row.edge_key in cut]
    ending = {line for line in lines.paths if any(device in removed for device, _port in line)}
    going = lines.cables_of(ending)
    staying = lines.cables_of(set(lines.paths) - ending)
    return [
        row
        for row in rows
        if _row_identity(row) not in staying and (_row_identity(row) in going or touches(row))
    ]


def _grouped_otherwise(
    rows: list[ForkConnection], keys: dict[tuple, str], lines: ForkLines
) -> bool:
    """Whether grouping ``rows`` by their stored ``edge_key`` gives other lines than the
    canvas draws. A line only drawn again changes its id on all its rows alike, so its
    group is the same one and this is False."""
    pairs = {(row.edge_key, lines.key_of(row, keys)) for row in rows}
    return len({old for old, _new in pairs}) != len(pairs) or (
        len({new for _old, new in pairs}) != len(pairs)
    )


def _link_paths_after_prune(
    stored, removed: set[str], released: list[ForkConnection]
) -> list[dict] | None:
    """The link paths a prune's version carries (BB-PATH-2): the latest version's,
    less every link with an end on a removed device or a cable among the released
    wires. A version that stored none (NULL, or not the stored form) gives NULL."""
    link_paths = link_paths_from_json(stored)
    if link_paths is None:
        return None
    gone = {_row_identity(row) for row in released}
    return link_paths_to_json(
        {
            key: hops
            for key, hops in link_paths.items()
            if not any(device in removed for device, _port in key)
            and not any(connection_identity(*hop, "L1") in gone for hop in hops)
        }
    )


async def _latest_fork_version(db: AsyncSession, fork_id: uuid.UUID) -> ForkVersion | None:
    """The fork's version with the highest number, its stored link paths included."""
    return (
        (
            await db.execute(
                select(ForkVersion)
                .where(ForkVersion.fork_id == fork_id)
                .order_by(ForkVersion.version_number.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )


async def _fork_connection_rows(db: AsyncSession, fork_id: uuid.UUID) -> list[ForkConnection]:
    return (
        (await db.execute(select(ForkConnection).where(ForkConnection.fork_id == fork_id)))
        .scalars()
        .all()
    )


async def _l3_rows_of_devices(
    db: AsyncSession, fork_id: uuid.UUID, device_ids: list[uuid.UUID]
) -> list[ForkL3Route]:
    """The routes a prune of ``device_ids`` releases (ADR 0014 phase 1, issue #34): a removed
    device's L3 routing intent releases outright, no edge-incidence reasoning needed (a route
    belongs to the switch itself, not to any particular edge, unlike a wiring hop that can be
    a surviving through-hop of a different edge)."""
    return (
        (
            await db.execute(
                select(ForkL3Route).where(
                    ForkL3Route.fork_id == fork_id, ForkL3Route.device_id.in_(device_ids)
                )
            )
        )
        .scalars()
        .all()
    )


async def _plan_prune(
    version: ForkVersion | None, rows: list[ForkConnection], removed: set[str]
) -> tuple[dict | None, list[ForkConnection], dict[uuid.UUID, str | None], bool]:
    """The saved canvas without the removed devices, the rows that release, the key
    of each row that stays, and whether the rows are grouped otherwise. A saved canvas
    that fails the shape check is read as none, and the version appended holds null."""
    stored = version.canvas_data if version is not None else None
    saved = (
        await readable_canvas_or_none(stored, kind="fork_version", row_id=version.id)
        if version is not None
        else None
    )
    lines = await load_fork_lines(
        saved,
        version.link_paths if version is not None else None,
        rows,
    )
    released = _rows_released_by_prune(rows, removed, lines)
    gone = {row.id for row in released}
    staying = [row for row in rows if row.id not in gone]
    # The lines that end on a removed device leave the canvas with it, so what they
    # shared with another line is that line's now.
    left = ForkLines(
        lines=tuple(
            (idx, info)
            for idx, info in lines.lines
            if str(info[0]) not in removed and str(info[1]) not in removed
        ),
        paths=None
        if lines.paths is None
        else {
            line: hops
            for line, hops in lines.paths.items()
            if not any(device in removed for device, _port in line)
        },
    )
    keys = left.key_by_cable()
    return (
        prune_canvas_for_devices(saved, removed)[0],
        released,
        {row.id: left.key_of(row, keys) for row in staying},
        _grouped_otherwise(staying, keys, left),
    )


async def _pruned_draft(
    draft: dict | None, removed: set[str], fork_id: uuid.UUID
) -> tuple[dict | None, bool]:
    # A draft that fails the shape check is left as it is (a later save
    # replaces it, and its membership check refuses a removed device).
    readable = await readable_canvas_or_none(draft, kind="fork", row_id=fork_id)
    if readable is None:
        return draft, False
    return prune_canvas_for_devices(readable, removed)


async def prune_fork_devices(
    db: AsyncSession,
    fork: ReservationFork,
    device_ids: list[uuid.UUID],
    device_set_number: int | None = None,
) -> ForkPruneResult:
    """Release removed devices' wiring from the fork's INTENDED set (issue #459).

    The ADR 0009 Decision 6 REMOVE half, redesigned to never read the draft canvas as
    wiring intent: the release is computed from ``fork_connections`` (the last saved
    wiring) and the lines of the last SAVED version (``ForkLines``), so an unsaved
    draft edit can neither be built nor released by a device removal. Effects in one
    transaction:

    - the released rows are deleted (their cross-reservation port claims free with
      them; a pure release computes no ``to_build``, so unlike a save this can never
      409 on a port claim, issue #462's deterministic trigger);
    - every row that stays takes its line's present key (issue #2283);
    - the stored DRAFT canvas is scrubbed of the removed devices' nodes and incident
      edges, leaving every other draft edit untouched (unsaved edges between remaining
      devices survive, un-built and un-released), so a later user save cannot rebuild
      wiring for a device the reservation no longer holds;
    - a fork_versions row is appended whose canvas is the last SAVED canvas pruned of
      the removed devices, never the draft, so the version history only ever snapshots
      saved states.

    Rides ``commit_fork_with_new_version`` exactly like save_fork; the reconcile hook
    re-reads the committed draft, latest version, and rows fresh, so a lost version
    race recomputes against the winner's committed state (including a winner save that
    replaced the draft). Idempotent: a replay finds nothing to release and returns
    ``changed`` False with no version appended (a draft-only scrub earns no version;
    drafts are cheap and fork_versions must only snapshot saved states).

    One prune that releases nothing does append a version: of a fork whose rows, grouped
    by their stored ``edge_key``, are not the lines its canvas draws, which a save before
    #2283 left behind. Execution paired those hops wrongly then, and only a new version
    makes it apply the fork again (WIRE-ORDER-3). The rows take their keys in it, so the
    replay finds them right.

    ``device_set_number`` is that of the device set the removed devices were judged against.
    It is taken before anything is read (``fork_device_set``), and again on a version-race
    retry, whose rollback gave it up.
    """
    removed = {str(d) for d in device_ids}
    fork_id, reservation_id = fork.id, fork.reservation_id
    await take_device_set(db, reservation_id, device_set_number)

    latest = await _latest_fork_version(db, fork_id)
    current_version = latest.version_number if latest is not None else 0
    _saved, to_release, _keys, grouped_otherwise = await _plan_prune(
        latest, await _fork_connection_rows(db, fork_id), removed
    )
    l3_to_release_precheck = await _l3_rows_of_devices(db, fork_id, device_ids)
    pruned_draft, draft_changed = await _pruned_draft(fork.canvas_data, removed, fork_id)

    if not to_release and not l3_to_release_precheck and not grouped_otherwise:
        if draft_changed:
            fork.canvas_data = pruned_draft
        await release_instances(db, fork_id, device_ids)
        await db.commit()
        return ForkPruneResult(
            fork_id=fork_id, version_number=current_version, changed=False, released=[]
        )

    result: dict = {}
    snapshot = ForkVersion(fork_id=fork_id, canvas_data=None)

    async def reconcile() -> None:
        await take_device_set(db, reservation_id, device_set_number)
        await release_instances(db, fork_id, device_ids)
        # Re-read committed state fresh: identical to the setup reads on the first
        # pass, and recomputed against the winner's rows on a version-race retry
        # (which may have replaced the draft, appended a version, or already released
        # some rows). The direct column select bypasses the stale in-session value a
        # rollback reapply restores.
        committed_draft = (
            await db.execute(
                select(ReservationFork.canvas_data).where(ReservationFork.id == fork_id)
            )
        ).scalar_one()
        fork.canvas_data = (await _pruned_draft(committed_draft, removed, fork_id))[0]

        latest_now = await _latest_fork_version(db, fork_id)
        rows_now = await _fork_connection_rows(db, fork_id)
        snapshot.canvas_data, release_rows, keys_now, _ = await _plan_prune(
            latest_now, rows_now, removed
        )
        snapshot.link_paths = _link_paths_after_prune(
            latest_now.link_paths if latest_now is not None else None, removed, release_rows
        )
        for row in release_rows:
            await db.delete(row)
        for row in rows_now:
            if row.id in keys_now:
                row.edge_key = keys_now[row.id]

        # ADR 0014 phase 1 (issue #34): release the removed devices' L3 routing
        # intent in the same transaction. Re-read fresh (mirroring the wiring
        # release just above) so a version-race retry recomputes against the
        # winner's committed rows rather than double-deleting or missing rows a
        # concurrent writer added.
        l3_release_rows = await _l3_rows_of_devices(db, fork_id, device_ids)
        for row in l3_release_rows:
            await db.delete(row)

        await db.flush()
        result["released"] = [_spec_from_row(row) for row in release_rows]

    await reconcile()
    await commit_fork_with_new_version(db, fork, snapshot, reconcile=reconcile)

    return ForkPruneResult(
        fork_id=fork_id,
        version_number=snapshot.version_number,
        changed=True,
        released=result["released"],
    )


__all__ = [
    "CanvasWiringResolution",
    "ForkLines",
    "ForkPruneResult",
    "ForkSaveResult",
    "WireSpec",
    "assert_endpoints_are_members",
    "assert_endpoints_are_members_of_the_newest_set",
    "assert_no_port_claims",
    "classify_element_edge",
    "connection_identity",
    "gate_l3_intent",
    "l3_intent_changed",
    "l3_row_from_spec",
    "line_keys",
    "load_fork_lines",
    "lock_port_claims",
    "node_to_device_map",
    "node_to_element_map",
    "prune_canvas_for_devices",
    "prune_fork_devices",
    "reconcile_by_identity",
    "reconcile_connection_sets",
    "reconcile_l3_route_sets",
    "resolve_canvas_wiring",
    "save_fork",
    "touched_devices_from_specs",
    "wired_ports_from_specs",
]
