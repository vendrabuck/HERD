"""Whether a dynamic request may still get a device (INV-DYN-16, issue #2674).

Execution stores a dynamic instance's device over HTTP and may die, or stop waiting, before
it has the answer. Its teardown then has to learn of a device it was never told about, and a
create that is still under way must not store one afterwards. Both are settled on one row for
each request: a create claims it before it stores the device, and a close marks it. Each
writes the row, so whichever comes second waits for the first one's transaction to end:

- the create first: the close sees its committed device;
- the close first: the create is refused, now and whenever it is sent again.
"""

import uuid
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.device import Device
from app.models.instance_request import InstanceRequest

INSTANCE_REQUEST_CLOSED_DETAIL = "This request's instance was torn down; it gets no device"


def _upsert(db: AsyncSession, request_id: uuid.UUID, closed_at: datetime | None):
    """Insert the request's row, or write the one there: a set `closed_at` stays as it is.
    The statement holds the row until the transaction ends."""
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    stmt = insert(InstanceRequest).values(request_id=request_id, closed_at=closed_at)
    return stmt.on_conflict_do_update(
        index_elements=["request_id"],
        set_={"closed_at": func.coalesce(InstanceRequest.closed_at, stmt.excluded.closed_at)},
    ).returning(InstanceRequest.closed_at)


async def claim_for_device(db: AsyncSession, request_id: uuid.UUID) -> None:
    """Take the request's row for the transaction that stores its device, or refuse with
    410 when the request is closed. A rollback gives the row up: claim again after it."""
    if await db.scalar(_upsert(db, request_id, None)) is not None:
        await db.rollback()
        raise HTTPException(status_code=410, detail=INSTANCE_REQUEST_CLOSED_DETAIL)


async def close_request(db: AsyncSession, request_id: uuid.UUID) -> None:
    """Close the request in the caller's transaction. Commits nothing."""
    await db.execute(_upsert(db, request_id, datetime.now(timezone.utc)))


async def close_and_find_device(db: AsyncSession, request_id: uuid.UUID) -> uuid.UUID | None:
    """Close the request and answer the device it has, which stays as it is, or None when
    it has none and never will. The device is read after the row is held, in a statement
    of its own, so a create this close waited for is seen."""
    await close_request(db, request_id)
    device_id = await db.scalar(select(Device.id).where(Device.request_id == request_id))
    await db.commit()
    return device_id
