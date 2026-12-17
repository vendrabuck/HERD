import asyncio
import uuid
from collections import deque
from collections.abc import Callable

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.connection import Connection
from app.schemas.pathfind import PathHop

# Hard ceiling on enumerated shortest paths returned for a single query. Dense
# fabrics (many parallel equal-cost routes through distinct intermediates) can
# blow up _enumerate_paths combinatorially; we truncate to keep latency and
# memory bounded. The post-enumeration dedupe collapses parallel cables through
# the same intermediates, so this cap bites only on genuinely distinct routes.
MAX_ENUMERATED_PATHS = 256


async def build_adjacency_graph(
    db: AsyncSession,
    device_ids: set[uuid.UUID] | None = None,
) -> dict[uuid.UUID, list[tuple[uuid.UUID, str, str]]]:
    """Load connections and build a bidirectional adjacency list.

    Each entry maps device_id to a list of (neighbor_id, local_port,
    remote_port). Bidirectional: if there is an edge A to B, both A maps to
    [B, ...] and B maps to [A, ...] are present so pathfinding is undirected.

    When device_ids is None the entire connections table is loaded (the
    instance-wide behavior, used during topology import). When a set is given,
    only the connected components containing those devices are loaded via
    iterative frontier expansion (issue #139): each round fetches every
    connection touching a known device and adds newly discovered neighbors to
    the frontier. This scopes the graph load to relevant fabrics, improving
    pathfind latency on large instances. The expansion never drops a legitimate
    path: every edge reachable from a seed device is loaded, including
    intermediates (e.g. patch panels) not themselves in device_ids.
    """
    graph: dict[uuid.UUID, list[tuple[uuid.UUID, str, str]]] = {}

    def _add(device_a_id, port_a, device_b_id, port_b):
        graph.setdefault(device_a_id, []).append((device_b_id, port_a, port_b))
        graph.setdefault(device_b_id, []).append((device_a_id, port_b, port_a))

    if device_ids is None:
        rows = (
            await db.execute(
                select(
                    Connection.device_a_id,
                    Connection.port_a,
                    Connection.device_b_id,
                    Connection.port_b,
                )
            )
        ).all()
        for device_a_id, port_a, device_b_id, port_b in rows:
            _add(device_a_id, port_a, device_b_id, port_b)
        return graph

    if not device_ids:
        return graph

    # Iterative connected-component expansion. ``known`` is every device whose
    # incident edges are already loaded; ``frontier`` is the set queried this
    # round. Both device_a_id and device_b_id are indexed, so each round is an
    # indexed lookup, and the round count is bounded by the component diameter.
    known: set[uuid.UUID] = set()
    seen_edges: set[uuid.UUID] = set()
    frontier: set[uuid.UUID] = set(device_ids)

    while frontier:
        rows = (
            await db.execute(
                select(
                    Connection.id,
                    Connection.device_a_id,
                    Connection.port_a,
                    Connection.device_b_id,
                    Connection.port_b,
                ).where(
                    or_(
                        Connection.device_a_id.in_(frontier),
                        Connection.device_b_id.in_(frontier),
                    )
                )
            )
        ).all()

        known |= frontier
        discovered: set[uuid.UUID] = set()
        for conn_id, device_a_id, port_a, device_b_id, port_b in rows:
            if conn_id not in seen_edges:
                seen_edges.add(conn_id)
                _add(device_a_id, port_a, device_b_id, port_b)
            for endpoint in (device_a_id, device_b_id):
                if endpoint not in known:
                    discovered.add(endpoint)

        frontier = discovered - known

    return graph


async def find_all_shortest_paths_async(
    graph: dict[uuid.UUID, list[tuple[uuid.UUID, str, str]]],
    source_id: uuid.UUID,
    target_id: uuid.UUID,
    *,
    source_port: str | None = None,
    target_port: str | None = None,
) -> list[list[PathHop]]:
    """Offload the CPU-bound BFS + path enumeration to a worker thread.

    ``find_all_shortest_paths`` and ``_enumerate_paths`` are pure-Python and can
    be expensive on large or dense graphs; running them on the event loop would
    stall every other cabling request. This wrapper keeps the sync functions
    sync and pushes the work to ``asyncio.to_thread`` so the loop stays free.
    ``source_port``/``target_port`` are threaded straight through to
    ``find_all_shortest_paths`` (issue #531); both default to None so every
    existing caller is unaffected.
    """
    return await asyncio.to_thread(
        find_all_shortest_paths,
        graph,
        source_id,
        target_id,
        source_port=source_port,
        target_port=target_port,
    )


async def find_all_shortest_paths_batch_async(
    graph: dict[uuid.UUID, list[tuple[uuid.UUID, str, str]]],
    pairs: list[tuple[uuid.UUID, uuid.UUID]],
) -> list[list[list[PathHop]]]:
    """Run the per-pair BFS for a whole batch inside one worker thread.

    The batch endpoint builds the adjacency graph once and then resolves every
    (source, target) pair against it in memory. Dispatching one thread per
    pair would cost a thread-pool hop per pair; running the whole loop in a
    single ``asyncio.to_thread`` call keeps the event loop free for the same
    price as one offload. Results are returned in request order, one
    path-list per pair (empty list when unreachable), matching the single-pair
    ``find_all_shortest_paths`` semantics exactly.
    """

    def _run() -> list[list[list[PathHop]]]:
        return [find_all_shortest_paths(graph, src, tgt) for src, tgt in pairs]

    return await asyncio.to_thread(_run)


def find_all_shortest_paths(
    graph: dict[uuid.UUID, list[tuple[uuid.UUID, str, str]]],
    source_id: uuid.UUID,
    target_id: uuid.UUID,
    *,
    source_port: str | None = None,
    target_port: str | None = None,
) -> list[list[PathHop]]:
    """Find all shortest-hop paths from source to target.

    BFS with multi-predecessor tracking enumerates all minimum-hop paths.
    Routes that traverse the same intermediate device sequence via different
    cables collapse to a single entry: parallel cables between the same pair
    look like one route, not N. Edge weights are uniform (1 hop). Returns
    empty list when target is unreachable or source not in graph. CPU-bound;
    called from find_all_shortest_paths_async which offloads to a worker
    thread. The distance dict tracks hop count per device; predecessors dict
    stores all (prev, local_port, remote_port) tuples at each hop distance
    so _enumerate_paths can reconstruct all paths in parallel. The enumeration
    is capped at MAX_ENUMERATED_PATHS per-sequence to prevent exponential
    explosion on dense fabrics (many equal-cost routes through distinct
    intermediate device sequences).

    ``source_port``/``target_port`` (issue #531) constrain the search to paths
    that leave ``source_id`` on that exact port and arrive at ``target_id`` on
    that exact port. Either may be given alone or both together; both default
    to None, which is today's unconstrained device-pair search. The invariant:
    the result is exactly the all-shortest-paths answer over the graph with
    the non-matching source-side and target-side edges removed, computed by
    two BFS-time edge filters rather than a post-hoc filter of the unconstrained
    answer, so a port constraint can select a LONGER route than the
    unconstrained shortest path when the direct edge does not carry the
    requested port. ``source_id == target_id`` keeps its current single-hop
    return regardless of either port, since there is no edge to filter.
    """
    if source_id == target_id:
        return [[PathHop(device_id=source_id)]]

    if source_id not in graph:
        return []

    # distance: device -> shortest hop count from source
    # predecessors: device -> list of (prev_device, port_out_from_prev, port_in_to_current)
    distance: dict[uuid.UUID, int] = {source_id: 0}
    predecessors: dict[uuid.UUID, list[tuple[uuid.UUID, str, str]]] = {}
    queue: deque[uuid.UUID] = deque([source_id])

    while queue:
        current = queue.popleft()
        if current == target_id:
            # Continue draining queue at the target's level so we capture all
            # equal-cost predecessors, but no further BFS expansion is needed.
            continue
        for neighbor_id, local_port, remote_port in graph.get(current, []):
            # Source-side filter: an edge leaving source_id must depart on
            # source_port when one is requested. ``current == source_id`` is the
            # only place this edge can be traversed (distance already pins
            # source_id at 0, so it is never re-queued as a neighbor).
            if current == source_id and source_port is not None and local_port != source_port:
                continue
            # Target-side filter: an edge arriving at target_id must arrive on
            # target_port when one is requested. target_id is only ever seen
            # here, as a neighbor, since the loop above never expands it.
            if neighbor_id == target_id and target_port is not None and remote_port != target_port:
                continue
            new_cost = distance[current] + 1
            if neighbor_id not in distance:
                distance[neighbor_id] = new_cost
                predecessors[neighbor_id] = [(current, local_port, remote_port)]
                queue.append(neighbor_id)
            elif new_cost == distance[neighbor_id]:
                predecessors[neighbor_id].append((current, local_port, remote_port))

    if target_id not in distance:
        return []

    all_paths = _enumerate_paths(predecessors, source_id, target_id)
    # Dedupe by intermediate-device sequence: parallel cables through the
    # same hops are one route to the operator, even if the cabling DB has N.
    seen: set[tuple[uuid.UUID, ...]] = set()
    unique: list[list[PathHop]] = []
    for path in all_paths:
        key = tuple(hop.device_id for hop in path[1:-1])
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
        if len(unique) >= MAX_ENUMERATED_PATHS:
            break
    return unique


def _enumerate_paths(
    predecessors: dict[uuid.UUID, list[tuple[uuid.UUID, str, str]]],
    source_id: uuid.UUID,
    target_id: uuid.UUID,
) -> list[list[PathHop]]:
    """Walk predecessor chains from target back to source reconstructing paths.

    Depth-first stack-based traversal: each stack entry is (current_device,
    trail_so_far). The trail is built from target to source (reversed at end).
    Enumeration dedupes by intermediate-device sequence as it runs and stops
    once MAX_ENUMERATED_PATHS distinct sequences are recorded, so a dense DAG
    (many parallel equal-cost routes) cannot blow up exponentially. The seen_keys
    set (intermediate device IDs only, excluding source and target) prevents
    retraversing the same route from different predecessor branches. Parallel
    cables through the same intermediates share a key and collapse to the first
    trail seen, still carrying valid ports for that route; the caller dedupes
    again on the same key (idempotent). The bound counts genuinely distinct
    intermediate sequences, not cable-level details.
    """
    # Each entry on the stack: (current_device, hops_so_far_from_target)
    # hops_so_far_from_target stores tuples (device, port_in, port_out_to_next)
    paths: list[list[PathHop]] = []
    seen_keys: set[tuple[uuid.UUID, ...]] = set()
    stack: list[tuple[uuid.UUID, list[tuple[uuid.UUID, str | None, str | None]]]] = [
        (target_id, [(target_id, None, None)])
    ]

    while stack:
        current, trail = stack.pop()
        if current == source_id:
            ordered = list(reversed(trail))
            hops = [
                PathHop(device_id=did, port_in=port_in, port_out=port_out)
                for did, port_in, port_out in ordered
            ]
            key = tuple(hop.device_id for hop in hops[1:-1])
            if key in seen_keys:
                continue
            seen_keys.add(key)
            paths.append(hops)
            if len(seen_keys) >= MAX_ENUMERATED_PATHS:
                break
            continue
        for prev_id, port_out_from_prev, port_in_to_current in predecessors.get(current, []):
            # Update the existing tail's port_in (target side of this edge).
            new_trail = trail.copy()
            tail_device, _, tail_port_out = new_trail[-1]
            new_trail[-1] = (tail_device, port_in_to_current, tail_port_out)
            new_trail.append((prev_id, None, port_out_from_prev))
            stack.append((prev_id, new_trail))

    return paths


# The test a resolver passes to ``choose_path``: True excludes the cable that leaves
# the first device on the first port and enters the second on the second.
CableFilter = Callable[[uuid.UUID, str, uuid.UUID, str], bool]


def choose_path(
    graph: dict[uuid.UUID, list[tuple[uuid.UUID, str, str]]],
    source_id: uuid.UUID,
    target_id: uuid.UUID,
    *,
    source_port: str | None = None,
    target_port: str | None = None,
    excluded: CableFilter | None = None,
) -> list[PathHop] | None:
    """The one shortest path a fork wires for a link, or None when there is none
    (BB-PATH-4).

    The path set is the one ``find_all_shortest_paths`` searches: it leaves
    ``source_id`` on ``source_port`` and enters ``target_id`` on ``target_port``
    when they are given, never passes through either end, and uses no cable
    ``excluded`` rejects. Among the shortest such paths the choice is fixed: at each
    step, from the source on, the cable taken is the one with the smallest
    ``(port it leaves on, port it enters on, text of the next device id)`` that still
    lies on a shortest path, so one database state always gives one answer whatever
    order the rows were read in. One breadth-first search back from the target, which
    stops when it reaches the source, and one walk forward: O(devices + cables) at
    most, and only the devices closer to the target than the source is in practice.
    """
    if source_id == target_id:
        return [PathHop(device_id=source_id)]
    if source_id not in graph:
        return None

    def usable(u: uuid.UUID, lp: str, v: uuid.UUID, rp: str) -> bool:
        if u == target_id or v == source_id:
            return False
        if u == source_id and source_port is not None and lp != source_port:
            return False
        if v == target_id and target_port is not None and rp != target_port:
            return False
        return not (excluded is not None and excluded(u, lp, v, rp))

    to_target: dict[uuid.UUID, int] = {target_id: 0}
    queue: deque[uuid.UUID] = deque([target_id])
    while queue and source_id not in to_target:
        current = queue.popleft()
        for neighbor, local_port, remote_port in graph.get(current, []):
            # The cable leaves `neighbor` on remote_port and enters `current` on local_port.
            if neighbor in to_target or not usable(neighbor, remote_port, current, local_port):
                continue
            to_target[neighbor] = to_target[current] + 1
            if neighbor == source_id:
                # Every device closer to the target than the source was found before
                # it (breadth first), and the walk below reads only those.
                break
            queue.append(neighbor)
    if source_id not in to_target:
        return None

    hops: list[PathHop] = []
    current, port_in = source_id, None
    while current != target_id:
        step = to_target[current] - 1
        best: tuple[str, str, str, uuid.UUID] | None = None
        for neighbor, local_port, remote_port in graph.get(current, []):
            if to_target.get(neighbor) != step:
                continue
            if not usable(current, local_port, neighbor, remote_port):
                continue
            candidate = (local_port, remote_port, str(neighbor), neighbor)
            if best is None or candidate[:3] < best[:3]:
                best = candidate
        assert best is not None  # a node at distance d > 0 has a usable step to d - 1
        hops.append(PathHop(device_id=current, port_in=port_in, port_out=best[0]))
        current, port_in = best[3], best[1]
    hops.append(PathHop(device_id=target_id, port_in=port_in, port_out=None))
    return hops
