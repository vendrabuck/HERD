"""The class of a statement the database refused, read from the driver's error alone.

THE one SQLSTATE reader for every service (moved here from inventory's
`app/services/db_refusal.py`, which imports it, for issue #1822). A refusal is named
by its SQLSTATE: the one Postgres gives through asyncpg, or, for the SQLite the unit
suites run on, the SQLSTATE its extended error code stands for. Never from the
exception's text, its arguments, or the statement: those carry the row's values, and
a name read from text would follow whatever a value spells.
"""

from sqlalchemy.exc import DBAPIError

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

# A unique constraint refused the row.
UNIQUE_VIOLATION = "23505"

# SQLSTATE class 22, "data exception": the database refused a value of the statement
# itself (22001 a string longer than its column, 22003 a number out of range, 22021 a
# character the encoding cannot hold, 22P05 one jsonb cannot hold, and the rest of
# the class). The same values are refused on every attempt, so a retry cannot succeed.
DATA_EXCEPTION_CLASS = "22"


def sqlstate_of(exc: DBAPIError) -> str | None:
    """The SQLSTATE of a refused statement: asyncpg's, or SQLite's error code mapped
    to the same classes. None when the driver gives neither."""
    orig = exc.orig
    sqlstate = getattr(orig, "sqlstate", None)
    if isinstance(sqlstate, str):
        return sqlstate
    return SQLITE_SQLSTATES.get(getattr(orig, "sqlite_errorname", None) or "")


def is_data_exception(exc: BaseException) -> bool:
    """Whether `exc` is a database refusal of SQLSTATE class 22 (`DATA_EXCEPTION_CLASS`),
    read through `sqlstate_of`. False for anything that is not a `DBAPIError` and for a
    refusal with no SQLSTATE."""
    if not isinstance(exc, DBAPIError):
        return False
    return (sqlstate_of(exc) or "")[:2] == DATA_EXCEPTION_CLASS
