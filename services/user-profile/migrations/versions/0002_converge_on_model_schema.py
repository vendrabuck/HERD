"""Converge an upgraded user-profile schema on the one its models build (issue #1348).

A fresh stack builds this schema with `create_all` from the models and stamps the
chain's head; a stack upgraded in place built it with this chain. The migration
parity suite (`services/common/tests/test_migration_model_parity_live_pg.py`)
compared the two and found them apart in the ways this revision removes. The
models are the target: they are what every fresh install, CI, and the gates run.

- Server defaults: a default only the chain set is dropped. Fresh installs, every
  test stack among them, have never had one.

Every step is written to be a no-op on a schema the models built (the suite
replays this revision on one and requires no change), so an install that mixes
the two shapes, a fresh stack that later ran newer migrations, converges object
by object.

On existing data: dropped defaults change only the catalog and touch no row. Every
lock taken here, at most ACCESS EXCLUSIVE (which blocks the table's reads and
writes), is held for the rest of this service's upgrade transaction: `alembic
upgrade head` runs every pending revision in one transaction and commits at the end.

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


def _drop_default(table: str, column: str) -> None:
    op.execute(f"ALTER TABLE {_q(table)} ALTER COLUMN {column} DROP DEFAULT")


def _set_default(table: str, column: str, default: str) -> None:
    op.execute(f"ALTER TABLE {_q(table)} ALTER COLUMN {column} SET DEFAULT {default}")


def upgrade() -> None:
    _drop_default("user_preferences", "saved_filters")
    _drop_default("user_preferences", "page_sizes")
    _drop_default("user_preferences", "extras")


def downgrade() -> None:
    _set_default("user_preferences", "extras", "'{}'")
    _set_default("user_preferences", "page_sizes", "'{}'")
    _set_default("user_preferences", "saved_filters", "'{}'")
