"""The numbers of the device status writes (issue #2533, RES-HOLD-14).

Inventory may apply a write long after reservations has stopped waiting for it. It refuses
one that comes after a write with a higher number, so the write with the highest number has to
know every change of who has the device. `draw` gives that: a change is committed before the
write that follows it draws, and a writer reads the holders after it has drawn, so it sees
every change whose own write has a lower number.

No clock is compared, reservations' and inventory's own included.
"""

from sqlalchemy import update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.status_write_counter import StatusWriteCounter


async def _alone(db: AsyncSession, stmt):
    """Run `stmt`, which locks the counter's row, as a transaction the database server ends
    itself, right after it. Every other status write waits for that row, so a commit sent from
    here would hold them all up when this process or its host stops before it is sent.

    `db` is committed first and gives its connection back, so its caller holds one at a time.
    `stmt` has a connection of its own: `db` never works in the mode that makes the server end
    it, also not when `stmt` fails and the caller goes on."""
    await db.commit()
    async with db.bind.connect() as own:
        await own.execution_options(isolation_level="AUTOCOMMIT")
        return await own.execute(stmt)


async def draw(db: AsyncSession) -> int:
    """The next number, for good when this returns: what `db` had uncommitted is committed
    too. The caller reads who has the devices AFTER this."""
    dialect = postgresql if db.bind.dialect.name == "postgresql" else sqlite
    stmt = dialect.insert(StatusWriteCounter).values(id=1, last_number=1)
    drawn = await _alone(
        db,
        stmt.on_conflict_do_update(
            index_elements=[StatusWriteCounter.id],
            set_={"last_number": StatusWriteCounter.last_number + 1},
        ).returning(StatusWriteCounter.last_number),
    )
    return drawn.scalar_one()


async def catch_up(db: AsyncSession, number: int) -> None:
    """Move the counter up to `number`, one inventory has applied, and commit, so that the
    write it left out for that is made again with a higher one. The counter is behind when this
    database is older than inventory's: it was restored, or made anew.

    This answers nothing, and the caller makes the write again whether the counter moved or
    not. A number at or below the counter need not have been drawn here: other writes may have
    moved the counter past an old one of inventory's while this one was on its way."""
    await _alone(
        db,
        update(StatusWriteCounter)
        .where(StatusWriteCounter.last_number < number)
        .values(last_number=number)
        .execution_options(synchronize_session=False),
    )
