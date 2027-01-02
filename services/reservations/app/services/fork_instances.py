"""Which devices of a reservation its dynamic requests made, for the fork that draws them
(RES-FORK-29).

Cabling draws them and keeps them drawn (TOPO-INST-1, TOPO-INST-2), once it was told which
they are. It is told with every fork create, and a create of a fork that exists says it
again. `instances_drawn` is what this process knows to be told, so that a fork from before
the instances were drawn is completed by the next read or sweep and by nothing after it.
"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass

from app.models.reservation import Reservation, ReservationStatus, usable_device_name
from app.services.fork_device_set import DeviceSet

logger = logging.getLogger(__name__)

# What the reads of one create may take. The fork's wiring waits for them, so when they
# take longer the fork is made without the instances, and they are drawn afterwards.
READ_SECONDS = 3.0

# What a node shows of its device, beside its name. Not the template's icon, which can be a
# whole image: the editor reads it with the device.
_SHOWN = ("topology_type", "connection_type", "template_name")

# The number of the device set whose instances cabling was told, and those instances, by
# reservation. In memory: after a restart each live reservation is told once more, which
# changes nothing that is drawn already.
_told: dict[uuid.UUID, tuple[int, frozenset[uuid.UUID]]] = {}


@dataclass(frozen=True)
class HeldInstances:
    """The instances a fork create names. Not `complete` when a device of the set could not
    be read, since it may be one."""

    devices: tuple[dict, ...] = ()
    complete: bool = True


async def held_instances(
    devices: DeviceSet,
    fetch: Callable[[list[uuid.UUID]], Awaitable[list[dict | BaseException]]],
    gone: type[BaseException],
) -> HeldInstances:
    """The instances among `devices`, as inventory reads them for this service. `gone` is
    what `fetch` gives for a device inventory does not have. Asks nothing for a reservation
    that booked none or is not live, and never raises."""
    if not devices.books_instances or devices.status != ReservationStatus.ACTIVE:
        return HeldInstances()
    device_ids = list(devices.device_ids)
    try:
        async with asyncio.timeout(READ_SECONDS):
            results = await fetch(device_ids)
    except TimeoutError:
        results = []
    found, unread = [], len(device_ids) - len(results)
    for device_id, result in zip(device_ids, results):
        if isinstance(result, dict):
            if result.get("request_id") is not None:
                found.append(_as_named(device_id, result))
        elif not isinstance(result, gone):
            unread += 1
    if unread:
        logger.warning(
            "%d device(s) of a live reservation could not be read, so its topology may lack "
            "an instance until they are",
            unread,
            extra={"action": "fork_instances_unread", "count": unread},
        )
    return HeldInstances(tuple(found), complete=unread == 0)


def _as_named(device_id: uuid.UUID, device: dict) -> dict:
    shown = {key: device[key] for key in _SHOWN if isinstance(device.get(key), str)}
    return {"id": str(device_id), "name": usable_device_name(device.get("name")), **shown}


def note_instances_told(
    reservation_id: uuid.UUID, devices: DeviceSet, instances: HeldInstances
) -> None:
    named = frozenset(uuid.UUID(device["id"]) for device in instances.devices)
    _told[reservation_id] = (devices.number, named)


def instances_drawn(reservation: Reservation, seen: Collection[uuid.UUID] | None = None) -> bool:
    """Whether cabling was told of the instances in the reservation's present device set.
    Given `seen`, the devices its canvas was just read to draw, they must be among them: a
    cabling from before it drew them took no notice."""
    number, named = _told.get(reservation.id, (None, frozenset()))
    return number == reservation.device_set_number and (seen is None or named <= set(seen))


def forget_instances_told(live: Collection[uuid.UUID]) -> None:
    """Drop what is kept for a reservation that is not among `live` any more."""
    for reservation_id in _told.keys() - set(live):
        del _told[reservation_id]
