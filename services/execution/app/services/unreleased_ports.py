"""The wiring rows not yet released on a set of switch ports (ADR 0019 phase 1).

Cabling asks `POST /internal/wiring/unreleased-ports` before it makes a connection shared,
so a port that one of HERD's wiring ledgers still holds is never turned into a protected
port (a removal HERD owes on it would then have to cross a protected port). A read: it
changes nothing.
"""

import uuid
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.route_assignment import RouteAssignment

RELEASED = "RELEASED"


async def unreleased_port_holds(
    db: AsyncSession, ports: Iterable[tuple[uuid.UUID, str]]
) -> list[dict]:
    """One entry per (port, reservation, layer) with a wiring row not RELEASED.

    `ports` are (device_id, port name) pairs. A port is held at:
      - L1 by an `l1_connection_assignments` row on that switch naming it as `port_a`
        or `port_b`;
      - L2 by an `l2_port_assignments` row on that switch and port;
      - L3 by a `route_assignments` row on that device whose stored `routes` hold a
        route with that `interface`.
    Any status but RELEASED counts (ACTIVE and FAILED either way). Entries are
    `{device_id, port, reservation_id, layer}` with `layer` `L1`, `L2`, or `L3`, each
    once, sorted by device_id, port, layer, and reservation_id (ids as text).
    """
    asked: dict[uuid.UUID, set[str]] = {}
    for device_id, port in ports:
        asked.setdefault(device_id, set()).add(port)
    if not asked:
        return []
    device_ids = list(asked)
    names = {port for device_ports in asked.values() for port in device_ports}
    held: set[tuple[str, str, str, str]] = set()

    def _hold(device_id: uuid.UUID, port, reservation_id: uuid.UUID, layer: str) -> None:
        if isinstance(port, str) and port in asked.get(device_id, ()):
            held.add((str(device_id), port, layer, str(reservation_id)))

    l1_rows = (
        await db.execute(
            select(L1ConnectionAssignment).where(
                L1ConnectionAssignment.switch_device_id.in_(device_ids),
                L1ConnectionAssignment.status != RELEASED,
                (L1ConnectionAssignment.port_a.in_(names))
                | (L1ConnectionAssignment.port_b.in_(names)),
            )
        )
    ).scalars()
    for row in l1_rows:
        _hold(row.switch_device_id, row.port_a, row.reservation_id, "L1")
        _hold(row.switch_device_id, row.port_b, row.reservation_id, "L1")

    l2_rows = (
        await db.execute(
            select(L2PortAssignment).where(
                L2PortAssignment.switch_device_id.in_(device_ids),
                L2PortAssignment.status != RELEASED,
                L2PortAssignment.port.in_(names),
            )
        )
    ).scalars()
    for row in l2_rows:
        _hold(row.switch_device_id, row.port, row.reservation_id, "L2")

    l3_rows = (
        await db.execute(
            select(RouteAssignment).where(
                RouteAssignment.device_id.in_(device_ids),
                RouteAssignment.status != RELEASED,
            )
        )
    ).scalars()
    for row in l3_rows:
        for route in row.routes or []:
            if isinstance(route, dict):
                _hold(row.device_id, route.get("interface"), row.reservation_id, "L3")

    return [
        {"device_id": device_id, "port": port, "reservation_id": reservation_id, "layer": layer}
        for device_id, port, layer, reservation_id in sorted(held)
    ]
