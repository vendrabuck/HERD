"""Converge an upgraded auth schema on the one its models build (issue #1348).

A fresh stack builds this schema with `create_all` from the models and stamps the
chain's head; a stack upgraded in place built it with this chain. The migration
parity suite (`services/common/tests/test_migration_model_parity_live_pg.py`)
compared the two and found them apart in the ways this revision removes. The
models are the target: they are what every fresh install, CI, and the gates run.

- Index names: an index the chain created by an explicit name is renamed to
  the name `index=True` gives it in the model (`ix_<schema>_<table>_<column>`).
- NOT NULL: a column the model declares NOT NULL is made so. In a timestamp
  column (each defaults to now()) a NULL can only come from an explicit NULL
  write; `users.is_active` and `refresh_tokens.revoked` have no server default, so
  there an insert outside the app that leaves them out writes NULL too. A NULL is
  first set to the value the app already reads it as: the time of this migration
  for a timestamp, false for `users.is_active` (a NULL reads as inactive: `not
  user.is_active` in Python, `is_active IS true` in SQL), and true for
  `refresh_tokens.revoked` (rotation reads and consumes only a row whose `revoked =
  false`, so a token with NULL there is already unusable).
- Server defaults: a default only the chain set is dropped. Fresh installs, every
  test stack among them, have never had one.

Every step is written to be a no-op on a schema the models built (the suite
replays this revision on one and requires no change), so an install that mixes
the two shapes, a fresh stack that later ran newer migrations, converges object
by object.

On existing data: renames and dropped defaults change only the catalog and touch no
row. Each NOT NULL step updates only the NULL rows (none on an install whose rows
were all written by the app) and then runs one ALTER TABLE, whose NOT NULL check
scans the table once. Every lock taken here, at most ACCESS EXCLUSIVE (which blocks
the table's reads and writes), is held for the rest of this service's upgrade
transaction: `alembic upgrade head` runs every pending revision in one transaction
and commits at the end.

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-30 00:00:00.000000
"""

import os

from alembic import op

revision = "0012"
down_revision = "0011"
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


def _drop_default(table: str, column: str) -> None:
    op.execute(f"ALTER TABLE {_q(table)} ALTER COLUMN {column} DROP DEFAULT")


def _set_default(table: str, column: str, default: str) -> None:
    op.execute(f"ALTER TABLE {_q(table)} ALTER COLUMN {column} SET DEFAULT {default}")


def upgrade() -> None:
    _rename_index("ix_api_tokens_principal_id", _model_index("api_tokens_principal_id"))
    _rename_index("ix_api_tokens_token_hash", _model_index("api_tokens_token_hash"))
    _drop_default("users", "role")
    _set_not_null("api_tokens", {"created_at": "now()"})
    _set_not_null("group_members", {"added_at": "now()"})
    _set_not_null("refresh_tokens", {"created_at": "now()", "revoked": "true"})
    _set_not_null("user_groups", {"created_at": "now()"})
    _set_not_null("users", {"created_at": "now()", "is_active": "false"})


def downgrade() -> None:
    _drop_not_null("users", ["created_at", "is_active"])
    _drop_not_null("user_groups", ["created_at"])
    _drop_not_null("refresh_tokens", ["created_at", "revoked"])
    _drop_not_null("group_members", ["added_at"])
    _drop_not_null("api_tokens", ["created_at"])
    _set_default("users", "role", "'USER'")
    _rename_index(_model_index("api_tokens_token_hash"), "ix_api_tokens_token_hash")
    _rename_index(_model_index("api_tokens_principal_id"), "ix_api_tokens_principal_id")
