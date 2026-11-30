"""Converge an upgraded integration schema on the one its models build (issue #1348).

A fresh stack builds this schema with `create_all` from the models and stamps the
chain's head; a stack upgraded in place built it with this chain. The migration
parity suite (`services/common/tests/test_migration_model_parity_live_pg.py`)
compared the two and found them apart in the ways this revision removes. The
models are the target: they are what every fresh install, CI, and the gates run.

- Index names: an index the chain created by an explicit name is renamed to
  the name `index=True` gives it in the model (`ix_<schema>_<table>_<column>`).
- Server defaults: a default only the chain set is dropped. Fresh installs, every
  test stack among them, have never had one.

Every step is written to be a no-op on a schema the models built (the suite
replays this revision on one and requires no change), so an install that mixes
the two shapes, a fresh stack that later ran newer migrations, converges object
by object.

On existing data: renames and dropped defaults change only the catalog and touch no
row. Every lock taken here, at most ACCESS EXCLUSIVE (which blocks the table's reads
and writes), is held for the rest of this service's upgrade transaction: `alembic
upgrade head` runs every pending revision in one transaction and commits at the end.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-30 00:00:00.000000
"""

import os

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def _q(name: str) -> str:
    return f"{_schema}.{name}" if _schema else name


def _model_index(rest: str) -> str:
    """The name `index=True` gives a column's index: ix_<schema>_<table>_<column>."""
    return f"ix_{_schema}_{rest}" if _schema else f"ix_{rest}"


def _rename_index(old: str, new: str) -> None:
    # IF EXISTS: where the model's name is already in place, nothing to do. Where
    # both names exist the rename fails loudly instead of guessing.
    op.execute(f"ALTER INDEX IF EXISTS {_q(old)} RENAME TO {new}")


def _drop_default(table: str, column: str) -> None:
    op.execute(f"ALTER TABLE {_q(table)} ALTER COLUMN {column} DROP DEFAULT")


def _set_default(table: str, column: str, default: str) -> None:
    op.execute(f"ALTER TABLE {_q(table)} ALTER COLUMN {column} SET DEFAULT {default}")


def upgrade() -> None:
    _rename_index(
        "ix_webhook_deliveries_subscription_id", _model_index("webhook_deliveries_subscription_id")
    )
    _drop_default("webhook_deliveries", "attempts")
    _drop_default("webhook_subscriptions", "is_active")


def downgrade() -> None:
    _set_default("webhook_subscriptions", "is_active", "true")
    _set_default("webhook_deliveries", "attempts", "0")
    _rename_index(
        _model_index("webhook_deliveries_subscription_id"), "ix_webhook_deliveries_subscription_id"
    )
