"""End a session's read transaction before a long wait.

A session takes a connection from its service's pool at its first statement and keeps it
until its transaction ends, a read's transaction included. A step that waits, on a driver,
on another service, or on the pool itself for a second connection, comes after this, so the
wait holds no pooled connection. RES-POOL-1 (reservations) and CFG-EXEC-24 (execution) say
which steps those are, and what is held across them all the same: a row of its own or a
lock on a connection outside the pool, never something in the transaction ended here.
"""

from sqlalchemy.ext.asyncio import AsyncSession


async def end_read_transaction(db: AsyncSession) -> None:
    """THE one way to give a session's connection back before a long wait. The caller has
    committed every write it owes and only read since.

    A commit, never a rollback or a close: a rollback expires every row the session
    loaded, whatever `expire_on_commit` says, and a close lets go of them, and the caller
    goes on with those rows and with the session. A commit that fails, on a connection lost
    meanwhile, raises; a caller that must go on all the same handles that itself.
    """
    await db.commit()
