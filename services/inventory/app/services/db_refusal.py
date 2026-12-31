"""The class of a statement the database refused, read from the driver's error alone.

A refusal is named by its SQLSTATE: the one Postgres gives through asyncpg, or, for
the SQLite the unit suites run on, the SQLSTATE its extended error code stands for.
Never from the exception's text, its arguments, or the statement: those carry the
row's values, and a name read from text would follow whatever a value spells. The
bulk importer's row reasons (INV-BULK-28), the device create and update answers
(INV-DEV-11), the dynamic-instance create (INV-DYN-4, INV-DYN-10), the template
and device config writes (``template_service._integrity_kind``), the template and
hypervisor deletes (INV-TPL-19, INV-HYP-7), the driver delete (INV-DRV-13), the
port writes (INV-PORT-3), the config version and apply job writes (CFG-VER-5,
CFG-JOB-7, CFG-JOB-12), the device group create, update, bulk add, and grant add
(INV-GRP-2, INV-GRP-6, INV-GRP-7), the driver upload and update (INV-DRV-8), and the
"No Pool" startup seed (INV-GRP-14) all classify through
``sqlstate_of``, which lives in ``herd_common.db_refusal`` (issue #1822) and is
imported here with ``SQLITE_SQLSTATES`` and ``UNIQUE_VIOLATION``. ``read_committed``
is the read-back after a commit that another request's delete can overtake: the
device, dynamic instance, port, template, hypervisor, device group, driver, config
version, and apply job creates, the template, hypervisor, device, device group,
driver, and port updates, the internal status write, and the scheduler's claim
(INV-DEV-2, INV-DEV-4, INV-DYN-6, INV-PORT-3, INV-PORT-7, INV-TPL-3, INV-TPL-15,
INV-HYP-2, INV-HYP-5, INV-DEV-8, INV-GRP-2, INV-GRP-18, INV-DRV-8, INV-DRV-10,
INV-STATUS-5, CFG-VER-5, CFG-JOB-7, CFG-JOB-12, CFG-STATE-2). ``answer_deadlock``
answers, for every route but the immediate apply of a configuration, the request
PostgreSQL refused to end a deadlock (INV-ERR-1).
"""

import logging
import uuid
from typing import TypeVar

from fastapi import Request
from fastapi.responses import JSONResponse
from herd_common.db_refusal import SQLITE_SQLSTATES, UNIQUE_VIOLATION, sqlstate_of
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

T = TypeVar("T")

# A foreign key refused the row.
FOREIGN_KEY_VIOLATION = "23503"

# Two transactions each waited for a lock of the other, and PostgreSQL ended this one.
DEADLOCK_DETECTED = "40P01"

DEADLOCK_DETAIL = "Another request held what this one needed; nothing was stored. Send it again"


async def answer_deadlock(request: Request, exc: DBAPIError) -> JSONResponse:
    """The app's handler of a database error no route answered itself (INV-ERR-1): a
    deadlock is 409 `DEADLOCK_DETAIL`, and 503 with the same text for a call that carries
    `X-Internal-Token`, since execution gives up a dynamic device on any 4xx and tries
    again after a 5xx. PostgreSQL has already undone the transaction. Any other error is
    raised again and stays the 500 it was, and so is a deadlock of an immediate apply, whose
    device may have the configuration already: "nothing was stored" would not be true."""
    if sqlstate_of(exc) != DEADLOCK_DETECTED or request.url.path.endswith("/apply"):
        raise exc
    logger.warning(
        "request refused: PostgreSQL ended a deadlock (%s)",
        type(exc).__name__,
        extra={"action": "deadlock_refused"},
    )
    status_code = 503 if "x-internal-token" in request.headers else 409
    return JSONResponse(status_code=status_code, content={"detail": DEADLOCK_DETAIL})


async def read_committed(db: AsyncSession, model: type[T], row_id: uuid.UUID) -> T | None:
    """A row this request just committed, read again from the database, or None when
    another request deleted it between the commit and this read (issue #1829): a
    device delete cascades to its ports, and a device or a row can be deleted by
    another request at any time. `populate_existing` replaces the instance this
    session holds, so the answer is the stored row, never the stale one; a refresh
    of an instance whose row is gone raises instead (a 500)."""
    return await db.get(model, row_id, populate_existing=True)


__all__ = [
    "DEADLOCK_DETAIL",
    "DEADLOCK_DETECTED",
    "FOREIGN_KEY_VIOLATION",
    "SQLITE_SQLSTATES",
    "UNIQUE_VIOLATION",
    "answer_deadlock",
    "read_committed",
    "sqlstate_of",
]
