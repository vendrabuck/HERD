"""Converge an upgraded ai-orchestrator schema on the one its models build (issue #1348).

A fresh stack builds this schema with `create_all` from the models and stamps the
chain's head; a stack upgraded in place built it with this chain. The migration
parity suite (`services/common/tests/test_migration_model_parity_live_pg.py`)
compared the two and found them apart in the ways this revision removes. The
models are the target: they are what every fresh install, CI, and the gates run.

- Server defaults: a default only the chain set is dropped. Fresh installs, every
  test stack among them, have never had one.
- `ix_recipe_drafts_user_created` (user_id, created_at), which migration 0004
  created and the model never declared, is dropped: drafts are read only by id
  (`db.get`), so no query uses it.

Every step is written to be a no-op on a schema the models built (the suite
replays this revision on one and requires no change), so an install that mixes
the two shapes, a fresh stack that later ran newer migrations, converges object
by object.

On existing data: dropped defaults and dropped indexes change only the catalog and
touch no row. Every lock taken here, at most ACCESS EXCLUSIVE (which blocks the
table's reads and writes), is held for the rest of this service's upgrade
transaction: `alembic upgrade head` runs every pending revision in one transaction
and commits at the end.

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-30 00:00:00.000000
"""

import os

from alembic import op

revision = "0006"
down_revision = "0005"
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
    _drop_default("ai_usage", "input_tokens")
    _drop_default("ai_usage", "output_tokens")
    _drop_default("ai_usage", "cache_creation_input_tokens")
    _drop_default("ai_usage", "cache_read_input_tokens")
    _drop_default("assistant_conversations", "turn_count")
    _drop_default("recipe_drafts", "valid")
    _drop_default("recipe_drafts", "attempts")
    op.execute(f"DROP INDEX IF EXISTS {_q('ix_recipe_drafts_user_created')}")


def downgrade() -> None:
    op.execute(
        f"CREATE INDEX IF NOT EXISTS ix_recipe_drafts_user_created "
        f"ON {_q('recipe_drafts')} (user_id, created_at)"
    )
    _set_default("recipe_drafts", "attempts", "0")
    _set_default("recipe_drafts", "valid", "false")
    _set_default("assistant_conversations", "turn_count", "0")
    _set_default("ai_usage", "cache_read_input_tokens", "0")
    _set_default("ai_usage", "cache_creation_input_tokens", "0")
    _set_default("ai_usage", "output_tokens", "0")
    _set_default("ai_usage", "input_tokens", "0")
