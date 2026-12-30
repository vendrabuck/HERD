"""The numbers of the device status writes (issue #2533, RES-HOLD-14).

Inventory may apply a write long after reservations has stopped waiting for it. It refuses
one that comes after a write with a higher number, so a higher number has to mean a newer
truth about who has the device. `draw` gives that: it holds the counter's row until its
caller commits, so of two callers the one with the higher number also read the holders later.

No clock is compared, reservations' and inventory's own included.
"""

from sqlalchemy import update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.status_write_counter import StatusWriteCounter


async def draw(db: AsyncSession) -> int:
    """The next number. The caller reads who has the devices AFTER this, in the same
    transaction, and commits before it calls inventory: every other status write waits for
    that commit."""
    dialect = postgresql if db.bind.dialect.name == "postgresql" else sqlite
    stmt = dialect.insert(StatusWriteCounter).values(id=1, last_number=1)
    drawn = await db.execute(
        stmt.on_conflict_do_update(
            index_elements=[StatusWriteCounter.id],
            set_={"last_number": StatusWriteCounter.last_number + 1},
        ).returning(StatusWriteCounter.last_number)
    )
    return drawn.scalar_one()


async def catch_up(db: AsyncSession, number: int) -> bool:
    """Move the counter up to `number`, one inventory has applied, and commit. True when it
    was behind: no write here had that number, so this database is older than inventory's (it
    was restored, or made anew), and the write that was left out has to be made again."""
    moved = await db.execute(
        update(StatusWriteCounter)
        .where(StatusWriteCounter.last_number < number)
        .values(last_number=number)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    return moved.rowcount == 1
