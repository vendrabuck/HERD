"""The order and the time limit of a canvas written to a fork (issues #2425 and #2426,
TOPO-ORDER-1 and TOPO-ORDER-2).

`take_turn` is called by every route that stores a caller's canvas or restores a version,
once it holds the fork's row lock. `commit_in_time` is that write's commit.
"""

import logging
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException
from herd_common.fork_write_order import (
    FORK_CANVAS_SUPERSEDED_ERROR,
    FORK_WRITE_EXPIRED_ERROR,
    WriteOrder,
)
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.fork import ForkCanvasMark

logger = logging.getLogger(__name__)

# How many page sessions a fork remembers: the ones that wrote last.
MAX_MARKS_PER_FORK = 32

FORK_CANVAS_SUPERSEDED_DETAIL = {
    "error": FORK_CANVAS_SUPERSEDED_ERROR,
    "message": (
        "This canvas was not stored, because a newer one from the same editor is already stored."
    ),
}
FORK_WRITE_EXPIRED_DETAIL = {
    "error": FORK_WRITE_EXPIRED_ERROR,
    "message": "The server took too long, so this attempt was not stored. Try again.",
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def refuse_expired(fork_id: uuid.UUID, apply_by: datetime | None, *, stage: str) -> None:
    """Raise the 409 of a write past the moment its commit had to start by."""
    if apply_by is None:
        return
    now = _utc_now()
    if now > apply_by:
        logger.warning(
            "%s fork_id=%s stage=%s seconds_late=%.6f",
            FORK_WRITE_EXPIRED_ERROR,
            fork_id,
            stage,
            (now - apply_by).total_seconds(),
        )
        raise HTTPException(status_code=409, detail=FORK_WRITE_EXPIRED_DETAIL)


async def take_turn(
    db: AsyncSession, fork_id: uuid.UUID, order: WriteOrder | None, apply_by: datetime | None
) -> None:
    """Refuse a canvas older than the newest this fork stored from the same session, and a
    write that is past its time. The caller holds the fork's row lock.

    One statement compares and raises the session's mark. The mark belongs to the write's
    transaction, so a write that is refused or fails later leaves none. A write with no
    `order` is not compared with any other.
    """
    if order is not None:
        await _raise_mark(db, fork_id, order)
    refuse_expired(fork_id, apply_by, stage="row_lock")


async def _raise_mark(db: AsyncSession, fork_id: uuid.UUID, order: WriteOrder) -> None:
    raised = {"number": order.number, "raised_at": _utc_now()}
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    taken = await db.scalar(
        insert(ForkCanvasMark)
        .values(fork_id=fork_id, session_id=order.session_id, **raised)
        .on_conflict_do_update(
            index_elements=["fork_id", "session_id"],
            set_=raised,
            where=ForkCanvasMark.number <= order.number,
        )
        .returning(ForkCanvasMark.number)
    )
    if taken is None:
        raise HTTPException(status_code=409, detail=FORK_CANVAS_SUPERSEDED_DETAIL)
    others = (ForkCanvasMark.fork_id == fork_id, ForkCanvasMark.session_id != order.session_id)
    newest_others = (
        select(ForkCanvasMark.session_id)
        .where(*others)
        .order_by(ForkCanvasMark.raised_at.desc(), ForkCanvasMark.session_id)
        .limit(MAX_MARKS_PER_FORK - 1)
    )
    await db.execute(
        delete(ForkCanvasMark)
        .where(*others, ForkCanvasMark.session_id.not_in(newest_others))
        .execution_options(synchronize_session=False)
    )


async def forget_marks(db: AsyncSession, fork_id: uuid.UUID) -> None:
    """Drop the marks of a fork that takes no more writes."""
    await db.execute(
        delete(ForkCanvasMark)
        .where(ForkCanvasMark.fork_id == fork_id)
        .execution_options(synchronize_session=False)
    )


async def commit_in_time(db: AsyncSession, fork_id: uuid.UUID, apply_by: datetime | None) -> None:
    """Commit, unless `apply_by` has passed once everything is written: a write may have
    waited for another transaction since it had the row lock."""
    if apply_by is not None:
        await db.flush()
        refuse_expired(fork_id, apply_by, stage="before_commit")
    await db.commit()
