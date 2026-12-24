"""A wiring state row for a test that stages one writer inside another's transaction.

The first record of a build on a reservation with no `reservation_wiring_state` row inserts
one and commits it before it takes its lock (`hold_wiring_state`). A test that stops a writer
at its first commit, or runs another writer there, means the commit of the record, so it
gives the reservation its state row beforehand.
"""

from app.services.l1_assignment_service import hold_wiring_state


async def give_state_row(session_factory, reservation_id) -> None:
    async with session_factory() as db:
        await hold_wiring_state(db, reservation_id)
        await db.commit()
