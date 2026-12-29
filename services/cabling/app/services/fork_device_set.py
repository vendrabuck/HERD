"""Which device set of its reservation a fork may be written for (TOPO-ORDER-3).

`take_device_set` is the ONE comparison: every write that depends on the set calls it in
its own transaction, and an edit of the set calls it alone, before the edit commits.
"""

import uuid

from fastapi import HTTPException
from herd_common.fork_device_set import FORK_DEVICE_SET_CHANGED_ERROR
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.fork import ForkDeviceSet


async def take_device_set(db: AsyncSession, reservation_id: uuid.UUID, number: int | None) -> None:
    """Keep `number` as the reservation's highest, or refuse it when a higher one was told.

    One statement compares, raises, and locks the row to the caller's commit. So a higher
    number waits for a write under way, and a write that comes after it is refused. The
    raise belongs to the caller's transaction: a write that fails leaves none. A caller
    from before the number sends none, and is compared with nothing.
    """
    if number is None:
        return
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    taken = await db.scalar(
        insert(ForkDeviceSet)
        .values(reservation_id=reservation_id, number=number)
        .on_conflict_do_update(
            index_elements=["reservation_id"],
            set_={"number": number},
            where=ForkDeviceSet.number <= number,
        )
        .returning(ForkDeviceSet.number)
    )
    if taken is not None:
        return
    told = await db.scalar(
        select(ForkDeviceSet.number).where(ForkDeviceSet.reservation_id == reservation_id)
    )
    raise HTTPException(
        status_code=409,
        detail={
            "error": FORK_DEVICE_SET_CHANGED_ERROR,
            "message": "The reservation's devices changed, so this was not stored.",
            "number": told,
        },
    )
