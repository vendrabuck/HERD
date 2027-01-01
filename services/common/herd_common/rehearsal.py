"""A rolled-back rehearsal session for import dry runs (issues #1017, #1064).

An importer that commits per row can run its dry run through the SAME service
path as a committing import by handing that path a rehearsal session instead
of the request session. On the rehearsal session each `commit()` only
releases a savepoint and each `rollback()` only rolls back to it (SQLAlchemy's
`join_transaction_mode="create_savepoint"`), so a dry run executes exactly the
checks and writes a committing run executes, a later row sees an earlier
row's write as it would on commit, and the outer transaction on the caller's
connection is rolled back on exit, writing nothing.

Dialect gate: pysqlite and aiosqlite emit no BEGIN until the first DML, so a
SAVEPOINT would open (and its RELEASE commit) the outermost SQLite
transaction; on SQLite an explicit BEGIN opens the outer transaction first.
Postgres needs no gate. This is the same dialect-gate idiom as
`herd_common.advisory_lock`.

Turns (issue #2600). A rehearsal holds every name and row it wrote until it ends, so
two at once could each hold what the other needs, and PostgreSQL then refuses a row of
one of them for nothing that is wrong with it. So the rehearsals that share a `turn`
run one after the other, whichever route each came by: one waits before its first
statement, holding nothing another request needs. The wait has two parts:

- within one process, a queue in the order of arrival (`asyncio.Lock`), which holds no
  database connection;
- between the processes of a service, an advisory lock of the rehearsal's own
  transaction, taken by the first of each process's queue. It is released with that
  transaction, so a rehearsal that fails, is canceled, or loses its process or its
  connection leaves no lock. SQLite has no such lock, and a SQLite database has one
  process: there the queue is the whole turn.

A turn that does not come within REHEARSAL_TURN_SECONDS, both parts together, is a 409
with TURN_NOT_REACHED_DETAIL. Only rehearsals take turns: a committing import never
waits for a turn, only, as any write does, for a name or row that the one rehearsal
under way holds.

`while_client_waits` ends a rehearsal whose client has left, so that it does not keep
the turn, or its place in the queue, for an answer nobody reads.

Users: inventory's device and template importers (issue #1017, where the
pattern was introduced) and its rehearsal of both together (issue #2610), and
cabling's topology importer (issue #1064). A new importer with a dry run should
use this helper rather than its own copy.
"""

import asyncio
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from typing import Any, TypeVar
from weakref import WeakKeyDictionary

import anyio
from fastapi import HTTPException, Request
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from herd_common.advisory_lock import advisory_key_from_string, is_postgres_dialect, xact_lock
from herd_common.db_refusal import sqlstate_of

_T = TypeVar("_T")

# The longest one rehearsal waits for its turn. ai-orchestrator gives an import 120
# seconds in all, so half of it is left for the rows.
REHEARSAL_TURN_SECONDS = 60.0
TURN_NOT_REACHED_DETAIL = (
    "Other dry runs are still running, so this one was not started and nothing was stored. "
    "Send it again in a minute."
)
# The status of an answer whose client has left. Nobody receives it; the request log does.
CLIENT_LEFT_STATUS = 499

_LOCK_NOT_AVAILABLE = "55P03"

# Each event loop's queues by turn: an `asyncio.Lock` belongs to the loop it is used on.
_queues: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = WeakKeyDictionary()


def _queue(turn: str) -> asyncio.Lock:
    """This process's queue for `turn`, first come, first served."""
    return _queues.setdefault(asyncio.get_running_loop(), {}).setdefault(turn, asyncio.Lock())


def turn_key(turn: str) -> int:
    """The advisory lock key that the processes of a service share for `turn`."""
    return advisory_key_from_string(f"import-rehearsal:{turn}")


def _turn_not_reached() -> HTTPException:
    return HTTPException(status_code=409, detail=TURN_NOT_REACHED_DETAIL)


@asynccontextmanager
async def _head_of_the_queue(turn: str, deadline: float) -> AsyncIterator[None]:
    queue = _queue(turn)
    try:
        async with asyncio.timeout_at(deadline):
            await queue.acquire()
    except TimeoutError:
        raise _turn_not_reached() from None
    try:
        yield
    finally:
        queue.release()


async def _lock_out_other_processes(db: AsyncSession, turn: str, deadline: float) -> None:
    """Take the turn's advisory lock in `db`'s open transaction, waiting until `deadline`.
    The bound is a `lock_timeout` for this one wait: the rows keep the one they had."""
    if not is_postgres_dialect(db.get_bind().dialect.name):
        return
    set_timeout = text("SELECT set_config('lock_timeout', :value, true)")
    rows_timeout = await db.scalar(text("SELECT current_setting('lock_timeout')"))
    # At least 1: a `lock_timeout` of 0 is no bound at all.
    left = max(1, int((deadline - asyncio.get_running_loop().time()) * 1000))
    await db.execute(set_timeout, {"value": f"{left}ms"})
    try:
        await xact_lock(db, turn_key(turn))
    except DBAPIError as exc:
        if sqlstate_of(exc) != _LOCK_NOT_AVAILABLE:
            raise
        raise _turn_not_reached() from None
    await db.execute(set_timeout, {"value": rows_timeout})


async def savepoint_connection(db: AsyncSession) -> AsyncConnection:
    """Ensure releasing a savepoint cannot commit the outer transaction on SQLite."""
    conn = await db.connection()
    if conn.dialect.name == "sqlite":
        raw = await conn.get_raw_connection()
        if not raw.driver_connection.in_transaction:
            await conn.exec_driver_sql("BEGIN")
    return conn


@asynccontextmanager
async def rehearsal_session(db: AsyncSession, turn: str) -> AsyncIterator[AsyncSession]:
    """Yield a session joined to `db`'s connection whose commits are savepoint
    releases; the outer transaction is always rolled back on exit.

    Rehearsals of one `turn` run one after the other (the module docstring). A service
    gives ONE name to all of its rehearsals, since any two of them can want the same
    rows. Enter it with no transaction open on `db`: the wait for the turn would hold
    its connection."""
    deadline = asyncio.get_running_loop().time() + REHEARSAL_TURN_SECONDS
    async with _head_of_the_queue(turn, deadline):
        try:
            conn = await savepoint_connection(db)
            await _lock_out_other_processes(db, turn, deadline)
            async with AsyncSession(
                bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
            ) as rehearsal:
                yield rehearsal
        finally:
            await db.rollback()


async def _left(request: Request) -> None:
    """Return when the client of `request`, whose body has been read, is gone."""
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def while_client_waits(request: Request, work: Coroutine[Any, Any, _T]) -> _T:
    """The result of `work`, which is canceled when the client of `request` leaves. For
    work that stores nothing, such as a rehearsal: a server runs a request to its end
    whether or not its client is still there. Read the body first."""
    working = asyncio.create_task(work)
    leaving = asyncio.create_task(_left(request))
    try:
        await asyncio.wait({working, leaving}, return_when=asyncio.FIRST_COMPLETED)
        if working.done():
            return working.result()
        raise HTTPException(status_code=CLIENT_LEFT_STATUS, detail="The client left")
    finally:
        working.cancel()
        leaving.cancel()
        # The request's own cleanup closes the session `work` uses, so `work` ends first. A
        # canceled scope (each service's logging middleware has one) cancels every wait in
        # it, and this one too without the shield.
        with anyio.CancelScope(shield=True):
            await asyncio.wait({working, leaving})
