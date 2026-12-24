"""No pooled connection is held while a driver runs (issue #2386, CFG-EXEC-24).

A session takes a connection from the service's pool at its first statement and keeps it
until its transaction ends, a read's transaction included. A driver call lasts as long as
its device takes to answer, so a session that read anything before one ends that
transaction first; the driver's result is then written on a connection taken after the
call. No lock lives in such a transaction: what is held across a driver call (a configure
lease, a wiring row's drive claim, a health row's claim) is a row of its own, and the
wiring pass slot has a connection outside the pool.
"""

from sqlalchemy.ext.asyncio import AsyncSession


async def end_read_transaction(db: AsyncSession) -> None:
    """THE one way to give a session's connection back before a driver call or another
    long wait. The caller has committed every write it owes and only read since.

    A commit, never a rollback or a close: a rollback expires every row the session
    loaded, and the caller goes on with those rows and with the session. A commit that
    fails, on a connection lost meanwhile, raises: nothing was started yet.
    """
    await db.commit()
