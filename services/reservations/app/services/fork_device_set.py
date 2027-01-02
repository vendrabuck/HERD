"""The number of a reservation's device set, on every call that depends on the set
(RES-FORK-28).

`for_device_set` is THE way such a call reaches cabling: it reads the set and its number
together, sends the call for them, and starts again with the present ones when cabling was
told a higher number. The comparison itself is cabling's (`take_device_set`, TOPO-ORDER-3).
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx
from herd_common.fork_device_set import FORK_DEVICE_SET_CHANGED_ERROR
from herd_common.upstream_body import UpstreamBodyUnusable, read_json_body
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.reservation import Reservation, ReservationDevice, ReservationStatus
from app.services.upstream_failure import UpstreamUnavailable

# How often one call is sent. Each refusal after the first needs another edit of the same
# reservation in the time of one call.
DEVICE_SET_TRIES = 3


class DeviceSetKeptChanging(UpstreamUnavailable):
    """Cabling refused the call for its number DEVICE_SET_TRIES times in a row, so the call
    changed nothing. The caller may ask again."""

    def __init__(self) -> None:
        super().__init__(
            "The reservation's devices kept changing, so nothing was stored. Try again."
        )


@dataclass(frozen=True)
class DeviceSet:
    """A reservation's device set as one read found it, with its number, and what else of
    the row a call for the set depends on."""

    number: int
    device_ids: tuple[uuid.UUID, ...]
    status: ReservationStatus
    # The topology version the reservation's fork is made from, None for the newest
    # (RES-TOPO-9). Never written after the booking, so it is the same on every try.
    booked_version_id: uuid.UUID | None
    # Whether a dynamic request made any of the devices. Requests never change (DYN-REQ-3).
    books_instances: bool = False

    def as_fields(self) -> dict:
        """What a call that is judged by the whole set sends of it."""
        return {
            "device_set_number": self.number,
            "member_device_ids": [str(d) for d in self.device_ids],
        }


async def device_set_to_send(
    reservation_id: uuid.UUID, told: int | None = None, db: AsyncSession | None = None
) -> DeviceSet:
    """The reservation's device set and its number, read under the row lock every edit of the
    set holds to its commit, so neither is half changed. Ends its transaction.

    `told` is the number cabling refused this reservation's own for. An edit under way has
    ended once the lock is held. If the stored number is still lower, the edit that told
    cabling never committed, and the number goes up past it: it names the same set still.

    Raises LookupError when there is no such reservation.
    """
    if db is not None:
        return await _read_under_the_lock(db, reservation_id, told)
    async with AsyncSessionLocal() as own:
        return await _read_under_the_lock(own, reservation_id, told)


async def _read_under_the_lock(
    db: AsyncSession, reservation_id: uuid.UUID, told: int | None
) -> DeviceSet:
    row = (
        await db.execute(
            select(
                Reservation.device_set_number,
                Reservation.status,
                Reservation.booked_topology_version_id,
                Reservation.dynamic_requests.any().label("books_instances"),
            )
            .where(Reservation.id == reservation_id)
            .with_for_update()
        )
    ).one_or_none()
    if row is None:
        await db.rollback()
        raise LookupError("Reservation not found")
    number = row.device_set_number
    if told is not None and number < told:
        number = told + 1
        await db.execute(
            update(Reservation)
            .where(Reservation.id == reservation_id)
            # Not a change a user could see, so `updated_at` stays.
            .values(device_set_number=number, updated_at=Reservation.updated_at)
            .execution_options(synchronize_session=False)
        )
    device_ids = (
        await db.execute(
            select(ReservationDevice.device_id).where(
                ReservationDevice.reservation_id == reservation_id
            )
        )
    ).scalars()
    found = DeviceSet(
        number,
        tuple(device_ids),
        row.status,
        row.booked_topology_version_id,
        row.books_instances,
    )
    await db.commit()
    return found


def told_number(resp: httpx.Response) -> int | None:
    """The highest number cabling was told, when `resp` refuses a lower one; else None."""
    if resp.status_code != 409:
        return None
    try:
        detail = read_json_body(resp, expect=dict).get("detail")
    except UpstreamBodyUnusable:
        return None
    if not isinstance(detail, dict) or detail.get("error") != FORK_DEVICE_SET_CHANGED_ERROR:
        return None
    number = detail.get("number")
    return number if isinstance(number, int) else 0


async def for_device_set(
    reservation_id: uuid.UUID,
    send: Callable[[DeviceSet], Awaitable[httpx.Response | None]],
    *,
    db: AsyncSession | None = None,
) -> tuple[httpx.Response | None, DeviceSet]:
    """Send a call for the reservation's present device set. Returns the answer and the set
    it was sent for, never a refusal of the number: `DeviceSetKeptChanging` after
    DEVICE_SET_TRIES of them. The answer is None when `send` found nothing to send.

    The reads go through `db`, a request's own session with nothing unwritten in it, or
    through one of their own. No transaction is open while the call is under way.
    """
    told = None
    for _ in range(DEVICE_SET_TRIES):
        devices = await device_set_to_send(reservation_id, told, db)
        resp = await send(devices)
        told = told_number(resp) if resp is not None else None
        if told is None:
            return resp, devices
    raise DeviceSetKeptChanging()
