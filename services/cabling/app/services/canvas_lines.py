"""The lines of a fork's canvas and the cables each of them runs over (BB-PATH-2,
TOPO-FORK-27).

A line is its two devices and its chosen ports, never its canvas edge id. Everything that
asks which lines a canvas draws, or compares the lines of two canvases, reads them here.
"""

import hashlib
import uuid

from app.services.canvas_nodes import (
    classify_element_edge,
    edge_port_constraints,
    node_to_device_map,
    node_to_element_map,
)

# One cable of a path: (device, port it leaves on, next device, port it enters on).
Hop = tuple[uuid.UUID, str, uuid.UUID, str]


def cable_key(da: uuid.UUID, pa: str | None, db_dev: uuid.UUID, pb: str | None) -> tuple:
    return tuple(sorted(((str(da), pa or ""), (str(db_dev), pb or ""))))


def link_identity(
    source: uuid.UUID, target: uuid.UUID, source_port: str | None, target_port: str | None
) -> tuple:
    """A link is its two devices and its chosen ports, either way round, not its canvas
    edge id (BB-PATH-2). An unchosen port reads as the empty name. The two ends are in
    a fixed order, the first being the smaller ``(device id text, port)``."""
    return cable_key(source, source_port, target, target_port)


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


def made_line_key(identity: tuple) -> str:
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
            edge_id if edge_id is not None and edge_id not in used else made_line_key(identity)
        )
        used.add(keys[identity])
    return keys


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
