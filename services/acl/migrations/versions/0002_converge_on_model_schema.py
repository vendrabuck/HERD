"""Converge an upgraded acl schema on the one its models build (issue #1348).

A fresh stack builds this schema with `create_all` from the models and stamps the
chain's head; a stack upgraded in place built it with this chain. The migration
parity suite (`services/common/tests/test_migration_model_parity_live_pg.py`)
compared the two and found them apart in the ways this revision removes. The
models are the target: they are what every fresh install, CI, and the gates run.

- NOT NULL: a column the model declares NOT NULL is made so. A NULL there can
  only come from an explicit NULL write; it is first set to the time of this
  migration (every one of these columns is a timestamp that defaults to now()).

Every step is written to be a no-op on a schema the models built (the suite
replays this revision on one and requires no change), so an install that mixes
the two shapes, a fresh stack that later ran newer migrations, converges object
by object.

On existing data: the NOT NULL step updates only the NULL rows (none on an install
whose rows were all written by the app) and then runs one ALTER TABLE, whose NOT
NULL check scans the table once. Every lock taken here, at most ACCESS EXCLUSIVE
(which blocks the table's reads and writes), is held for the rest of this service's
upgrade transaction: `alembic upgrade head` runs every pending revision in one
transaction and commits at the end.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-30 00:00:00.000000
"""

import os

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def _q(name: str) -> str:
    return f"{_schema}.{name}" if _schema else name


def _set_not_null(table: str, fills: dict[str, str]) -> None:
    """Fill each column's NULLs with the value the app already reads them as, then
    forbid NULL. One ALTER TABLE, so its NOT NULL check scans the table once."""
    for column, fill in fills.items():
        op.execute(f"UPDATE {_q(table)} SET {column} = {fill} WHERE {column} IS NULL")
    clauses = ", ".join(f"ALTER COLUMN {column} SET NOT NULL" for column in fills)
    op.execute(f"ALTER TABLE {_q(table)} {clauses}")


def _drop_not_null(table: str, columns: list[str]) -> None:
    clauses = ", ".join(f"ALTER COLUMN {column} DROP NOT NULL" for column in columns)
    op.execute(f"ALTER TABLE {_q(table)} {clauses}")


def upgrade() -> None:
    _set_not_null("resource_grants", {"granted_at": "now()"})


def downgrade() -> None:
    _drop_not_null("resource_grants", ["granted_at"])
