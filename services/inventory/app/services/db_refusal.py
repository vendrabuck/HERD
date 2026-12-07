"""The class of a statement the database refused, read from the driver's error alone.

A refusal is named by its SQLSTATE: the one Postgres gives through asyncpg, or, for
the SQLite the unit suites run on, the SQLSTATE its extended error code stands for.
Never from the exception's text, its arguments, or the statement: those carry the
row's values, and a name read from text would follow whatever a value spells. The
bulk importer's row reasons (INV-BULK-28), the device create and update answers
(INV-DEV-11), the dynamic-instance create (INV-DYN-4, INV-DYN-10), and the template
and device config writes (``template_service._integrity_kind``) all classify through
``sqlstate_of``, which lives in ``herd_common.db_refusal`` (issue #1822) and is
imported here with ``SQLITE_SQLSTATES``.
"""

from herd_common.db_refusal import SQLITE_SQLSTATES, sqlstate_of

# A unique constraint refused the row.
UNIQUE_VIOLATION = "23505"
# A foreign key refused the row.
FOREIGN_KEY_VIOLATION = "23503"

__all__ = ["FOREIGN_KEY_VIOLATION", "SQLITE_SQLSTATES", "UNIQUE_VIOLATION", "sqlstate_of"]
