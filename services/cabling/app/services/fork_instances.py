"""The instances of a reservation in its fork's canvas (TOPO-INST rules).

An instance is a device one of the reservation's dynamic requests made. Nobody draws it in
the topology the booking is made from, since it does not exist yet, so the fork draws it:
each one the reservation holds exactly once, in every canvas the fork stores.

Reservations says which devices are instances (``take_instances``), and ``fork_instances``
keeps that, so every write of a canvas is judged here with no call to another service.
``canvas_with_instances`` is the ONE place that adds their nodes, and gives each its place.
"""

import uuid
from collections.abc import Collection, Iterable, Mapping

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.fork import ForkInstance, ForkStatus_ACTIVE, ReservationFork
from app.schemas.fork import InstanceDevice
from app.services.canvas_nodes import is_device_node
from app.services.canvas_shape import readable_canvas_or_none
from app.services.fork_device_set import take_device_set

# A device node's box as the editor draws it: an icon over its name, type, template, and
# status. The box is as wide as the name, which does not wrap. Nothing here knows the font,
# so a character takes more than most do.
NODE_WIDTH = 160.0
NODE_HEIGHT = 160.0
NAME_PADDING = 32.0
CHARACTER_WIDTH = 9.0
WIDE_CHARACTER_WIDTH = 18.0
# The clear space between the drawing and the instances, and between two of them.
GAP = 40.0
INSTANCES_IN_A_ROW = 5
# A node farther out than this is no part of the drawing a person can look at, and a
# coordinate near it still tells two places apart.
FARTHEST = 1e9


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _mapping(value: object) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _device_id(node: dict) -> uuid.UUID | None:
    """The device a node draws, however the canvas spells its id."""
    if not is_device_node(node):
        return None
    try:
        return uuid.UUID(node["data"]["device"].get("id"))
    except (AttributeError, TypeError, ValueError):
        return None


def _width_for(name: object) -> float:
    text = name if isinstance(name, str) else ""
    wide = sum(1 for c in text if not c.isascii())
    drawn = (len(text) - wide) * CHARACTER_WIDTH + wide * WIDE_CHARACTER_WIDTH
    return max(NODE_WIDTH, drawn + NAME_PADDING)


def _width_of(node: dict) -> float:
    """How wide a node of the drawing is: as it was measured, or by its name."""
    for width in (_mapping(node.get("measured")).get("width"), node.get("width")):
        known = _number(width)
        if known is not None and 0 < known <= FARTHEST:
            return known
    data = _mapping(node.get("data"))
    named = _mapping(data.get("device")).get("name") or _mapping(data.get("element")).get("label")
    return _width_for(named)


def _place_of(node: dict) -> tuple[float, float]:
    """Where the editor draws a node: at the origin when its stored place is no place."""
    at = _mapping(node.get("position"))
    x, y = _number(at.get("x")), _number(at.get("y"))
    return (0.0, 0.0) if x is None or y is None else (x, y)


def _corner_beside(nodes: Iterable[dict]) -> tuple[float, float]:
    """The top left corner of the free space right of everything drawn."""
    places = [(*_place_of(node), _width_of(node)) for node in nodes]
    seen = [(x, y, width) for x, y, width in places if max(abs(x), abs(y)) <= FARTHEST]
    if not seen:
        return 0.0, 0.0
    return max(x + width for x, _, width in seen) + GAP, min(y for _, y, _ in seen)


def _node_id(device_id: uuid.UUID, taken: Collection[object]) -> str:
    made = f"instance-{device_id}"
    while made in taken:
        made += "-"
    return made


def _nodes_beside(nodes: list[dict], missing: list[tuple[uuid.UUID, dict]]) -> list[dict]:
    """A node for each device of ``missing``, in rows right of ``nodes``."""
    left, top = _corner_beside(nodes)
    step = max(_width_for(device.get("name")) for _, device in missing) + GAP
    taken = {node.get("id") for node in nodes if isinstance(node.get("id"), str)}
    return [
        {
            "id": _node_id(device_id, taken),
            "type": "deviceNode",
            "position": {
                "x": left + (place % INSTANCES_IN_A_ROW) * step,
                "y": top + (place // INSTANCES_IN_A_ROW) * (NODE_HEIGHT + GAP),
            },
            "data": {"device": {"id": str(device_id), **device}},
        }
        for place, (device_id, device) in enumerate(missing)
    ]


def _named(node: dict, device: dict) -> dict:
    """The node, with what is known of its device when it has no name: once the
    reservation has ended the device is gone, and only the node still says what it was."""
    stored = node["data"]["device"]
    if stored.get("name") or not device.get("name"):
        return node
    known = {key: value for key, value in stored.items() if value is not None}
    return {**node, "data": {**node["data"], "device": {**device, **known, "name": device["name"]}}}


def canvas_with_instances(
    canvas: dict | None, held: Mapping[uuid.UUID, dict], gone: Collection[uuid.UUID] = ()
) -> dict | None:
    """``canvas`` with every instance of ``held`` drawn once and none of ``gone``.

    ``held`` maps an instance to what its node stores of it. The node that is there stays
    as it is, and takes a name only when it has none; a second one of the same instance
    goes, and its lines go to the first. An instance of ``gone`` goes with its lines. Every
    other node and line, and their order, is left alone, and the canvas itself is answered
    when there is nothing to do.
    """
    nodes = (canvas or {}).get("nodes") or []
    drawn: dict[uuid.UUID, object] = {}
    dropped: dict[object, object] = {}
    kept = []
    for node in nodes:
        device_id = _device_id(node)
        if device_id in gone:
            dropped[node.get("id")] = None
        elif device_id in drawn:
            dropped[node.get("id")] = drawn[device_id]
        elif device_id in held:
            drawn[device_id] = node.get("id")
            kept.append(_named(node, held[device_id]))
        else:
            kept.append(node)
    missing = sorted(
        ((device_id, device) for device_id, device in held.items() if device_id not in drawn),
        key=lambda item: (str(item[1].get("name") or ""), str(item[0])),
    )
    if not missing and len(kept) == len(nodes) and all(a is b for a, b in zip(kept, nodes)):
        return canvas
    made = _nodes_beside(kept, missing) if missing else []
    edges = (canvas or {}).get("edges") or []
    if dropped:
        edges = _edges_without(edges, dropped, {node.get("id") for node in kept})
    return {**(canvas or {}), "nodes": [*kept, *made], "edges": edges}


def _edges_without(
    edges: list[dict], dropped: Mapping[object, object], kept: Collection[object]
) -> list[dict]:
    """The lines once the ``dropped`` nodes are gone: one to a second node of an instance
    goes to the first, and one to an instance that left goes with it."""
    left = []
    for edge in edges:
        ends = {
            end: dropped[edge.get(end)]
            for end in ("source", "target")
            if edge.get(end) in dropped and edge.get(end) not in kept
        }
        if None not in ends.values():
            left.append({**edge, **ends} if ends else edge)
    return left


async def draw_instances(
    db: AsyncSession,
    fork_id: uuid.UUID,
    canvas: dict | None,
    members: Collection[uuid.UUID] | None = None,
) -> dict | None:
    """``canvas`` as the fork stores it: with the instances its reservation holds.

    ``members`` is the device set the write was made for, when the write carries one. The
    answer holds for the caller's transaction once it has the fork's row lock.
    """
    rows = (
        (await db.execute(select(ForkInstance).where(ForkInstance.fork_id == fork_id)))
        .scalars()
        .all()
    )
    if not rows:
        return canvas
    held = {
        row.device_id: row.device
        for row in rows
        if (row.held if members is None else row.device_id in members)
    }
    return canvas_with_instances(canvas, held, {row.device_id for row in rows} - held.keys())


INSTANCES_NOT_DRAWN_DETAIL = (
    "This canvas does not show every dynamic instance of the reservation, so nothing was "
    "saved. Reload the page, then commit again."
)


async def require_instances_drawn(
    db: AsyncSession,
    fork_id: uuid.UUID,
    canvas: dict | None,
    members: Collection[uuid.UUID] | None,
) -> None:
    """Refuse a save whose canvas lacks an instance the reservation holds.

    An editor from before instances were drawn sends its device change only after its save
    was stored, and that change leaves out a device its canvas no longer draws, which
    destroys an instance. The editor of today sends every instance back.
    """
    held = {
        row.device_id
        for row in await db.scalars(select(ForkInstance).where(ForkInstance.fork_id == fork_id))
        if (row.held if members is None else row.device_id in members)
    }
    if held - {_device_id(node) for node in (canvas or {}).get("nodes") or []}:
        raise HTTPException(status_code=409, detail=INSTANCES_NOT_DRAWN_DETAIL)


async def keep_instances(
    db: AsyncSession,
    fork_id: uuid.UUID,
    instances: Iterable[InstanceDevice],
    members: Collection[uuid.UUID],
) -> None:
    """Store the instances, and which of them are ``members``. One that left the set stays
    known as one that is not held, so that no older canvas brings it back. Does not commit."""
    known = {
        row.device_id: row
        for row in (
            await db.execute(select(ForkInstance).where(ForkInstance.fork_id == fork_id))
        ).scalars()
    }
    for instance in instances:
        row = known.get(instance.id)
        if row is None:
            row = known[instance.id] = ForkInstance(fork_id=fork_id, device_id=instance.id)
            db.add(row)
        row.device = instance.as_drawn()
    for device_id, row in known.items():
        row.held = device_id in members
    await db.flush()


async def release_instances(
    db: AsyncSession, fork_id: uuid.UUID, device_ids: Collection[uuid.UUID]
) -> None:
    """The reservation gave these devices up. Does not commit."""
    await db.execute(
        update(ForkInstance)
        .where(ForkInstance.fork_id == fork_id, ForkInstance.device_id.in_(device_ids))
        .values(held=False)
        .execution_options(synchronize_session=False)
    )


async def draw_in_existing_fork(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    instances: Collection[InstanceDevice],
    members: Collection[uuid.UUID],
    device_set_number: int | None,
) -> None:
    """Draw the instances in the draft of a fork that was made before they were known.

    The draft alone: a version is what somebody committed, and the next Commit's version
    draws them. An archived fork is a record, and a draft that cannot be read is left for
    the next write to replace.
    """
    fork = (
        await db.execute(
            select(ReservationFork)
            .where(ReservationFork.reservation_id == reservation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if fork.status != ForkStatus_ACTIVE:
        await db.rollback()
        return
    await take_device_set(db, reservation_id, device_set_number)
    await keep_instances(db, fork.id, instances, members)
    draft = await readable_canvas_or_none(fork.canvas_data, kind="fork", row_id=fork.id)
    if draft is not None or fork.canvas_data is None:
        drawn = await draw_instances(db, fork.id, draft)
        if drawn is not draft:
            fork.canvas_data = drawn
    await db.commit()
