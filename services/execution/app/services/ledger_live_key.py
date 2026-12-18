"""One live row per L1 and L2 ledger key, the writers' side (issue #2029, WIRE-LEDGER-3).

The database holds each key to one row that is not RELEASED: on L1
`uq_l1_live_per_res_switch_pair` over (reservation, switch, canonical port pair), on L2
`uq_l2_live_per_res_switch_port_vlan` over (reservation, switch, port, VLAN allocation).
A write that would give a key a second live row (an insert, or on L2 a write that moves
a row onto an allocation) and loses a race to another writer of the key is refused with
SQLSTATE 23505. The writer rolls the whole session back (not a savepoint: every writer
here either wrote nothing before, or wrote only what it decides again) and decides
again against the key as it now stands, a lost round, which finds the winner and
writes on it through the writer's own update branch. This is the L3 shape of
`route_service._insert_live_pin` (#2007), kept apart from it because an L1 or L2 row
has no route list to widen.

A refusal is classified by its SQLSTATE through `herd_common.db_refusal.sqlstate_of`,
the one reader; any other refusal is rolled back and raised, never retried.
"""

import logging

from herd_common.db_refusal import UNIQUE_VIOLATION, sqlstate_of
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# How many rounds one call of an L1 or L2 key writer decides and writes in before it
# gives up (`LiveRowWriteRefused`). A round is lost only when another writer committed
# a live row of the key after this call read the key; the next round finds that row
# and writes on it, so a second loss needs that row released, or moved, by yet another
# writer in the meantime. Each loss is a concurrent writer's commit; nothing here waits
# or sleeps. `route_service.LIVE_PIN_INSERT_ATTEMPTS` is the L3 count.
LIVE_ROW_ROUNDS = 3


class LiveRowWriteRefused(RuntimeError):
    """Every one of the `LIVE_ROW_ROUNDS` rounds of an L1 or L2 key writer lost to a
    concurrent writer of the key (issue #2029). The session is rolled back and nothing
    was written; the caller's pass fails as on any database error (the consumer's
    message is redelivered, a retry pass logs the batch failure)."""


async def lose_round_on_unique_refusal(db: AsyncSession, exc: IntegrityError) -> None:
    """Roll the session back after `exc` (issue #2029); return when `exc` is a unique
    violation (SQLSTATE 23505), so the caller goes round again, and raise `exc` for any
    other refusal."""
    await db.rollback()
    if sqlstate_of(exc) != UNIQUE_VIOLATION:
        raise exc


async def insert_live_row(db: AsyncSession, row, what: str) -> bool:
    """Add `row` and commit (issue #2029). True when the row was committed. False when a
    unique index refused it (SQLSTATE 23505): the session is rolled back, so the
    transaction PostgreSQL aborted is ended and nothing of it is written, and the caller
    reads the key again to find the winner. Any other refusal is rolled back and raised.
    `what` names the ledger and key for the one INFO line a refusal logs."""
    db.add(row)
    try:
        await db.commit()
    except IntegrityError as exc:
        await lose_round_on_unique_refusal(db, exc)
        logger.info(
            "%s insert for reservation %s lost to a concurrent writer's live row; "
            "writing on that row instead",
            what,
            row.reservation_id,
            extra={"action": "ledger_live_row_insert_lost"},
        )
        return False
    return True
