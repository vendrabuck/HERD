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
"No Pool" membership and startup seed (INV-DEV-4, INV-GRP-14) all classify through
``sqlstate_of``. ``read_committed`` is the read-back after a commit that another
request's delete can overtake: the device, dynamic instance, port, template,
hypervisor, device group, driver, config version, and apply job creates, the
template, hypervisor, device, device group, driver, and port updates, the internal
status write, and the scheduler's claim (INV-DEV-2, INV-DEV-4, INV-DYN-6, INV-PORT-3,
INV-PORT-7, INV-TPL-3, INV-TPL-15, INV-HYP-2, INV-HYP-5, INV-DEV-8, INV-GRP-2,
INV-GRP-18, INV-DRV-8, INV-DRV-10, INV-STATUS-5, CFG-VER-5, CFG-JOB-7, CFG-JOB-12,
CFG-STATE-2).
"""

import uuid
from typing import TypeVar

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

T = TypeVar("T")

# A unique constraint refused the row.
UNIQUE_VIOLATION = "23505"
# A foreign key refused the row.
FOREIGN_KEY_VIOLATION = "23503"

# SQLite's extended error codes (`sqlite3.Error.sqlite_errorname`) for the SQLSTATE
# classes the callers distinguish.
SQLITE_SQLSTATES = {
    "SQLITE_CONSTRAINT_UNIQUE": "23505",
    "SQLITE_CONSTRAINT_PRIMARYKEY": "23505",
    "SQLITE_CONSTRAINT_FOREIGNKEY": "23503",
    "SQLITE_CONSTRAINT_NOTNULL": "23502",
    "SQLITE_CONSTRAINT_CHECK": "23514",
    "SQLITE_TOOBIG": "22001",
}


def sqlstate_of(exc: DBAPIError) -> str | None:
    """The SQLSTATE of a refused statement: asyncpg's, or SQLite's error code mapped
    to the same classes. None when the driver gives neither."""
    orig = exc.orig
    sqlstate = getattr(orig, "sqlstate", None)
    if isinstance(sqlstate, str):
        return sqlstate
    return SQLITE_SQLSTATES.get(getattr(orig, "sqlite_errorname", None) or "")


async def read_committed(db: AsyncSession, model: type[T], row_id: uuid.UUID) -> T | None:
    """A row this request just committed, read again from the database, or None when
    another request deleted it between the commit and this read (issue #1829): a
    device delete cascades to its ports, and a device or a row can be deleted by
    another request at any time. `populate_existing` replaces the instance this
    session holds, so the answer is the stored row, never the stale one; a refresh
    of an instance whose row is gone raises instead (a 500)."""
    return await db.get(model, row_id, populate_existing=True)
