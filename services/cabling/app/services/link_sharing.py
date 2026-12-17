"""Shared links: the sharing chain, its checks, and the change (ADR 0019 phase 1).

A connection is `exclusive` or `shared` (BB-SHARE-1 to BB-SHARE-4). A `shared`
connection's ends are never claimed by a fork, so any number of active forks may wire
through it. Only a recorded trunk between Layer 2 switches may be shared, and the
cables of one trunk change together.

The chain of a connection is found by a walk over the cabling graph: it starts with
the connection, and at every device whose template has no driver (inventory answers no
`connection_type` for it, a patch panel for example) it takes in every other cable at
that device and goes on. A device that has a driver ends the walk there. Pathfinding
treats a driverless device as joining every cable that reaches it, so the walk takes
in every cable a path could continue on, and a server cabled to the same patch panel
as a trunk is part of that trunk's chain (and makes it unshareable).

Making a chain `shared` is refused with 422 when an end of the walk is a Layer 1
switch (a channel, which HERD must cross-connect), or any device that is not a Layer 2
switch, or when the ends hold fewer than two distinct Layer 2 switches. It is refused
with 409 while execution holds a wiring row that is not released for a port of the
chain, and with 503 when execution or inventory cannot answer. Making a chain
`exclusive` is refused with 409 while more than one active fork uses one of its cables
(BB-SHARE-4).

Lock order (BB-PATH-6): both directions take the `forkport:<device>:<port>` advisory
keys of every end of every chain cable, distinct and sorted, the same keys a fork save
takes for the wires it builds (`fork_save_service.lock_port_keys`), and only then read
the chain again and count forks. The inventory and execution calls run before any lock
is taken.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

import httpx
from fastapi import HTTPException
from herd_common.internal_client import InternalTokenAuth, call_service
from herd_common.upstream_body import WRONG_FIELD, UpstreamBodyUnusable, read_json_body
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.connection import SHARING_EXCLUSIVE, SHARING_SHARED, Connection
from app.models.fork import ForkConnection, ForkStatus_ACTIVE, ReservationFork
from app.services.device_types import (
    LAYER_1_SWITCH,
    LAYER_2_SWITCH,
    DeviceTypesUnavailable,
    fetch_device_types,
)
from app.services.fork_save_service import lock_port_keys

logger = logging.getLogger(__name__)

# The most cables one chain may hold. Two ends per cable gives at most 200 ports, the
# most one unreleased-ports request to execution carries.
SHARING_CHAIN_MAX_CABLES = 100

EXECUTION_TIMEOUT_SECONDS = 4.0
# Ports per unreleased-ports request: at 6 bytes a character a port name of 255
# characters is 1530 bytes, and an entry with its uuid and keys about 1594, so 40
# entries are at most 63,772 bytes, under the smallest body limit a service may be
# given (64 KiB). A chain's 200 ports are five requests.
UNRELEASED_PORTS_CHUNK = 40

WIRING_LAYERS = frozenset({"L1", "L2", "L3"})

INVENTORY_UNAVAILABLE_DETAIL = (
    "Could not read the chain's devices from inventory; nothing was changed. Retry the request."
)
EXECUTION_UNAVAILABLE_DETAIL = (
    "Could not check the wiring of the chain's ports; nothing was changed. Retry the request."
)
NOT_SWITCH_TO_SWITCH_MESSAGE = (
    "Only a chain of cables between two Layer 2 switches, through devices with no "
    "driver, can be shared"
)
LAYER1_CHANNEL_MESSAGE = "A Layer 1 channel cannot be shared"
CHAIN_TOO_LONG_MESSAGE = f"The chain holds more than {SHARING_CHAIN_MAX_CABLES} cables"
PORTS_WIRED_MESSAGE = (
    "A port of the chain is wired by a reservation; it can be shared once that wiring is released"
)
LINK_IN_USE_MESSAGE = (
    "The shared link is used by more than one active reservation; it can be made "
    "exclusive when at most one uses it"
)
CHAIN_CHANGED_MESSAGE = "The chain's cabling changed while it was being checked; retry the request"


class UnreleasedPortsUnavailable(Exception):
    """Execution gave no usable answer for the chain's wiring rows."""


@dataclass
class SharingChain:
    """The cables one sharing change acts on, and what the walk learned on the way.

    ``cables`` are sorted by id text. ``ends`` are the devices with a driver (or
    unknown to inventory) where the walk stopped. ``device_types`` maps every device
    the walk classified to its `connection_type`, None for a device with no driver;
    a device inventory does not know is absent.
    """

    cables: list[Connection]
    ends: set[uuid.UUID]
    device_types: dict[uuid.UUID, str | None]
    unknown_devices: frozenset[uuid.UUID] = frozenset()
    too_long: bool = False

    @property
    def cable_ids(self) -> list[uuid.UUID]:
        return [cable.id for cable in self.cables]

    def ports(self) -> list[tuple[uuid.UUID, str]]:
        """Every end of every chain cable, distinct, sorted by device id text then port."""
        found = {(c.device_a_id, c.port_a) for c in self.cables} | {
            (c.device_b_id, c.port_b) for c in self.cables
        }
        return sorted(found, key=lambda item: (str(item[0]), item[1]))


async def fetch_unreleased_ports(ports: list[tuple[uuid.UUID, str]]) -> list[dict[str, str]]:
    """Ask execution which of these ports have a wiring row that is not released.

    The answer is the contract's `held` list, each entry checked: a UUID `device_id`
    and `reservation_id`, a `port` that was asked for on that device, and a `layer`
    of `L1`, `L2`, or `L3`. A failed call, a status other than 200, or a body that
    does not match raises ``UnreleasedPortsUnavailable``: an unknown answer is never read as "none".
    The ports are asked ``UNRELEASED_PORTS_CHUNK`` at a time, one request after
    another; the answers are joined and returned sorted by device id, port, layer,
    reservation id.
    """
    if not ports:
        return []
    held: list[dict[str, str]] = []
    for start in range(0, len(ports), UNRELEASED_PORTS_CHUNK):
        held.extend(await _unreleased_ports_chunk(ports[start : start + UNRELEASED_PORTS_CHUNK]))
    held.sort(key=lambda h: (h["device_id"], h["port"], h["layer"], h["reservation_id"]))
    return held


async def _unreleased_ports_chunk(ports: list[tuple[uuid.UUID, str]]) -> list[dict[str, str]]:
    asked = {(str(device_id), port) for device_id, port in ports}
    try:
        resp = await call_service(
            settings.execution_service_url,
            "POST",
            "/internal/wiring/unreleased-ports",
            json_body={"ports": [{"device_id": str(d), "port": p} for d, p in ports]},
            timeout=EXECUTION_TIMEOUT_SECONDS,
            auth=InternalTokenAuth(token=settings.internal_api_token),
        )
    except (httpx.HTTPError, RuntimeError) as exc:
        raise UnreleasedPortsUnavailable(type(exc).__name__) from None
    if resp.status_code != 200:
        raise UnreleasedPortsUnavailable(f"status {resp.status_code}")
    held: list[dict[str, str]] = []
    try:
        body = read_json_body(resp, expect=dict)
        entries = body.get("held")
        if not isinstance(entries, list):
            raise UpstreamBodyUnusable(WRONG_FIELD)
        for entry in entries:
            if not isinstance(entry, dict):
                raise UpstreamBodyUnusable(WRONG_FIELD)
            device_id, port = entry.get("device_id"), entry.get("port")
            reservation_id, layer = entry.get("reservation_id"), entry.get("layer")
            if not all(isinstance(v, str) for v in (device_id, port, reservation_id, layer)):
                raise UpstreamBodyUnusable(WRONG_FIELD)
            try:
                device_text = str(uuid.UUID(device_id))
                reservation_text = str(uuid.UUID(reservation_id))
            except ValueError:
                raise UpstreamBodyUnusable(WRONG_FIELD) from None
            if (device_text, port) not in asked or layer not in WIRING_LAYERS:
                raise UpstreamBodyUnusable(WRONG_FIELD)
            held.append(
                {
                    "device_id": device_text,
                    "port": port,
                    "reservation_id": reservation_text,
                    "layer": layer,
                }
            )
    except UpstreamBodyUnusable as exc:
        raise UnreleasedPortsUnavailable(exc.reason) from None
    return held


async def _cables_at(db: AsyncSession, device_ids: set[uuid.UUID]) -> list[Connection]:
    if not device_ids:
        return []
    return list(
        (
            await db.execute(
                select(Connection)
                .execution_options(populate_existing=True)
                .where(
                    or_(
                        Connection.device_a_id.in_(device_ids),
                        Connection.device_b_id.in_(device_ids),
                    )
                )
            )
        )
        .scalars()
        .all()
    )


async def walk_chain(
    db: AsyncSession,
    start: Connection,
    *,
    known_types: dict[uuid.UUID, str | None] | None = None,
) -> SharingChain:
    """Walk the chain of ``start`` (see the module docstring).

    Device types are read from inventory one round per step of the walk, only for
    devices not already in ``known_types``. Stops early with ``too_long`` set once
    more than ``SHARING_CHAIN_MAX_CABLES`` cables are found. Raises
    ``DeviceTypesUnavailable`` when inventory cannot answer.
    """
    return await _walk(db, start, dict(known_types or {}), fetch=True)


async def walk_chain_cached(
    db: AsyncSession,
    start: Connection,
    known_types: dict[uuid.UUID, str | None],
    unknown_devices: frozenset[uuid.UUID],
) -> SharingChain | None:
    """The same walk with no inventory call; None when it reaches a device whose type
    the first walk did not learn (the cabling changed in between)."""
    try:
        return await _walk(db, start, dict(known_types), fetch=False, missing=set(unknown_devices))
    except _UnknownDevice:
        return None


class _UnknownDevice(Exception):
    pass


async def _walk(
    db: AsyncSession,
    start: Connection,
    types: dict[uuid.UUID, str | None],
    *,
    fetch: bool,
    missing: set[uuid.UUID] | None = None,
) -> SharingChain:
    classified: set[uuid.UUID] = set(types)
    missing = missing if missing is not None else set()
    cables: dict[uuid.UUID, Connection] = {start.id: start}
    ends: set[uuid.UUID] = set()
    expanded: set[uuid.UUID] = set()
    pending = {start.device_a_id, start.device_b_id}
    while pending:
        unknown = sorted((pending - classified) - missing, key=str)
        if unknown:
            if not fetch:
                raise _UnknownDevice()
            answer = await fetch_device_types(unknown)
            for device_id in unknown:
                if device_id in answer:
                    types[device_id] = answer[device_id]
                    classified.add(device_id)
                else:
                    missing.add(device_id)
        driverless: set[uuid.UUID] = set()
        for device_id in pending:
            if device_id in classified and types[device_id] is None:
                driverless.add(device_id)
            else:
                ends.add(device_id)
        expanded |= driverless
        next_pending: set[uuid.UUID] = set()
        for cable in await _cables_at(db, driverless):
            if cable.id not in cables:
                cables[cable.id] = cable
                if len(cables) > SHARING_CHAIN_MAX_CABLES:
                    return SharingChain(
                        cables=sorted(cables.values(), key=lambda c: str(c.id)),
                        ends=ends,
                        device_types=types,
                        unknown_devices=frozenset(missing),
                        too_long=True,
                    )
            for device_id in (cable.device_a_id, cable.device_b_id):
                if device_id not in expanded and device_id not in ends:
                    next_pending.add(device_id)
        pending = next_pending
    return SharingChain(
        cables=sorted(cables.values(), key=lambda c: str(c.id)),
        ends=ends,
        device_types={d: t for d, t in types.items() if d in classified},
        unknown_devices=frozenset(missing),
    )


def shareability_refusal(chain: SharingChain) -> dict | None:
    """The 422 body a change to `shared` would get for this chain, or None when the
    chain may be shared. Checked in this order: too long, a Layer 1 switch end, an end
    that is not a Layer 2 switch, fewer than two distinct Layer 2 switch ends."""
    if chain.too_long:
        return {"error": "sharing_chain_too_long", "message": CHAIN_TOO_LONG_MESSAGE}
    layer1 = sorted(str(d) for d in chain.ends if chain.device_types.get(d, "") == LAYER_1_SWITCH)
    if layer1:
        return {
            "error": "sharing_layer1_channel",
            "message": LAYER1_CHANNEL_MESSAGE,
            "device_ids": layer1,
        }
    other = sorted(str(d) for d in chain.ends if chain.device_types.get(d) != LAYER_2_SWITCH)
    if other:
        return {
            "error": "sharing_not_switch_to_switch",
            "message": NOT_SWITCH_TO_SWITCH_MESSAGE,
            "device_ids": other,
        }
    if len(chain.ends) < 2:
        return {
            "error": "sharing_not_switch_to_switch",
            "message": NOT_SWITCH_TO_SWITCH_MESSAGE,
            "device_ids": sorted(str(d) for d in chain.ends),
        }
    return None


async def reservations_using(db: AsyncSession, cables: list[Connection]) -> list[str]:
    """Reservation ids, distinct and sorted, of the ACTIVE forks with a wire on one of
    these cables (the wire's two ends equal the cable's two ends, either way round)."""
    if not cables:
        return []
    identities = set()
    devices: set[uuid.UUID] = set()
    for cable in cables:
        identities.add(
            _ends_identity(cable.device_a_id, cable.port_a, cable.device_b_id, cable.port_b)
        )
        devices.update((cable.device_a_id, cable.device_b_id))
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
                ReservationFork.status == ForkStatus_ACTIVE,
                ForkConnection.device_a_id.in_(devices),
                ForkConnection.device_b_id.in_(devices),
            )
        )
    ).all()
    found = {
        str(reservation_id)
        for da, pa, db_dev, pb, reservation_id in rows
        if _ends_identity(da, pa, db_dev, pb) in identities
    }
    return sorted(found)


def _ends_identity(da: uuid.UUID, pa: str, db_dev: uuid.UUID, pb: str) -> tuple:
    return tuple(sorted(((str(da), pa), (str(db_dev), pb))))


async def apply_sharing(
    db: AsyncSession,
    connection: Connection,
    sharing: str,
    actor: str,
    *,
    creating: bool = False,
) -> list[uuid.UUID]:
    """Make the chain of ``connection`` `shared` or `exclusive` and commit.

    Returns the ids of the cables whose value changed, sorted by text (empty when
    every cable of the chain already had the value; nothing is written then).
    Raises HTTPException with the statuses the module docstring lists; nothing is
    written on a refusal.

    ``creating`` is the create path: ``connection`` is a new row, already flushed
    with the requested value, that counts as changing (so its ports are checked) and
    gets no `modified_by`.
    """
    try:
        chain = await walk_chain(db, connection)
    except DeviceTypesUnavailable as exc:
        logger.warning("sharing_device_types_unavailable", extra={"reason": str(exc)})
        raise HTTPException(status_code=503, detail=INVENTORY_UNAVAILABLE_DETAIL) from None

    if sharing == SHARING_SHARED:
        refusal = shareability_refusal(chain)
        if refusal is not None:
            raise HTTPException(status_code=422, detail=refusal)
    elif chain.too_long:
        raise HTTPException(
            status_code=422,
            detail={"error": "sharing_chain_too_long", "message": CHAIN_TOO_LONG_MESSAGE},
        )

    to_change = [
        cable
        for cable in chain.cables
        if cable.sharing != sharing or (creating and cable.id == connection.id)
    ]
    if not to_change:
        return []

    if sharing == SHARING_SHARED:
        try:
            held = await fetch_unreleased_ports(chain.ports())
        except UnreleasedPortsUnavailable as exc:
            logger.warning("sharing_unreleased_ports_unavailable", extra={"reason": str(exc)})
            raise HTTPException(status_code=503, detail=EXECUTION_UNAVAILABLE_DETAIL) from None
        if held:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "sharing_ports_wired",
                    "message": PORTS_WIRED_MESSAGE,
                    "held": held,
                },
            )

    # BB-PATH-6: the fork saves' keys, then the chain read again under them.
    await lock_port_keys(db, chain.ports())
    again = await walk_chain_cached(db, connection, chain.device_types, chain.unknown_devices)
    if again is None or [c.id for c in again.cables] != chain.cable_ids:
        raise HTTPException(
            status_code=409,
            detail={"error": "sharing_chain_changed", "message": CHAIN_CHANGED_MESSAGE},
        )
    if sharing == SHARING_EXCLUSIVE:
        users = await reservations_using(db, again.cables)
        if len(users) > 1:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "shared_link_in_use",
                    "message": LINK_IN_USE_MESSAGE,
                    "reservation_ids": users,
                },
            )
    changed: list[uuid.UUID] = []
    for cable in again.cables:
        if creating and cable.id == connection.id:
            changed.append(cable.id)
        elif cable.sharing != sharing:
            cable.sharing = sharing
            cable.modified_by = actor
            changed.append(cable.id)
    await db.commit()
    return sorted(changed, key=str)
