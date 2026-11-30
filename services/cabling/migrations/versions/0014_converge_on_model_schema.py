"""Converge an upgraded cabling schema on the one its models build (issue #1348).

A fresh stack builds this schema with `create_all` from the models and stamps the
chain's head; a stack upgraded in place built it with this chain. The migration
parity suite (`services/common/tests/test_migration_model_parity_live_pg.py`)
compared the two and found them apart in the ways this revision removes. The
models are the target: they are what every fresh install, CI, and the gates run.

- Index names: an index the chain created by an explicit name is renamed to
  the name `index=True` gives it in the model (`ix_<schema>_<table>_<column>`).
- Constraint names: a constraint the chain named itself is renamed to the
  model's name (Postgres's default `<table>_<column>_key`, or the model's own).
- NOT NULL: a column the model declares NOT NULL is made so. A NULL there can
  only come from an explicit NULL write; it is first set to the time of this
  migration (every one of these columns is a timestamp that defaults to now()).
- Server defaults: a default only the chain set is dropped. Fresh installs, every
  test stack among them, have never had one.
- `reservation_fork.reservation_id`: the model declares one unique index
  (`index=True, unique=True`); the chain built a unique constraint
  (`uq_reservation_fork_reservation`) plus a plain index on the same column. The
  model's unique index is built first, so uniqueness holds throughout, and the
  two chain objects are then dropped.

Every step is written to be a no-op on a schema the models built (the suite
replays this revision on one and requires no change), so an install that mixes
the two shapes, a fresh stack that later ran newer migrations, converges object
by object.

On existing data: renames, dropped defaults, and dropped indexes and constraints
change only the catalog and touch no row. Each NOT NULL step updates only the NULL
rows (none on an install whose rows were all written by the app) and then runs one
ALTER TABLE, whose NOT NULL check scans the table once. Building the unique index on
reservation_fork reads the whole table; it cannot fail on existing rows, since the
constraint it replaces already enforces the same uniqueness. Every lock taken here,
at most ACCESS EXCLUSIVE (which blocks the table's reads and writes), is held for
the rest of this service's upgrade transaction: `alembic upgrade head` runs every
pending revision in one transaction and commits at the end.

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-30 00:00:00.000000
"""

import os

from alembic import op

revision = "0014"
down_revision = "0013"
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


def _rename_constraint(table: str, old: str, new: str) -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = '{_q(table)}'::regclass AND conname = '{old}'
            ) THEN
                ALTER TABLE {_q(table)} RENAME CONSTRAINT {old} TO {new};
            END IF;
        END
        $$
        """
    )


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
    _rename_index("ix_fork_connections_device_a_id", _model_index("fork_connections_device_a_id"))
    _rename_index("ix_fork_connections_device_b_id", _model_index("fork_connections_device_b_id"))
    _rename_index("ix_fork_connections_fork_id", _model_index("fork_connections_fork_id"))
    _rename_index("ix_fork_l3_routes_fork_id", _model_index("fork_l3_routes_fork_id"))
    _rename_index("ix_fork_versions_fork_id", _model_index("fork_versions_fork_id"))
    _rename_constraint(
        "topology_templates", "uq_topology_templates_name", "topology_templates_name_key"
    )
    _drop_default("connections", "connection_type")
    _drop_default("topology_versions", "author_name")
    _set_not_null("topologies", {"created_at": "now()", "updated_at": "now()"})
    op.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS {_model_index('reservation_fork_reservation_id')} "
        f"ON {_q('reservation_fork')} (reservation_id)"
    )
    op.execute(
        f"ALTER TABLE {_q('reservation_fork')} "
        "DROP CONSTRAINT IF EXISTS uq_reservation_fork_reservation"
    )
    op.execute(f"DROP INDEX IF EXISTS {_q('ix_reservation_fork_reservation_id')}")


def downgrade() -> None:
    op.execute(
        f"CREATE INDEX IF NOT EXISTS ix_reservation_fork_reservation_id "
        f"ON {_q('reservation_fork')} (reservation_id)"
    )
    op.execute(
        f"ALTER TABLE {_q('reservation_fork')} "
        "ADD CONSTRAINT uq_reservation_fork_reservation UNIQUE (reservation_id)"
    )
    op.execute(f"DROP INDEX IF EXISTS {_q(_model_index('reservation_fork_reservation_id'))}")
    _drop_not_null("topologies", ["created_at", "updated_at"])
    _set_default("topology_versions", "author_name", "''")
    _set_default("connections", "connection_type", "'ethernet'")
    _rename_constraint(
        "topology_templates", "topology_templates_name_key", "uq_topology_templates_name"
    )
    _rename_index(_model_index("fork_versions_fork_id"), "ix_fork_versions_fork_id")
    _rename_index(_model_index("fork_l3_routes_fork_id"), "ix_fork_l3_routes_fork_id")
    _rename_index(_model_index("fork_connections_fork_id"), "ix_fork_connections_fork_id")
    _rename_index(_model_index("fork_connections_device_b_id"), "ix_fork_connections_device_b_id")
    _rename_index(_model_index("fork_connections_device_a_id"), "ix_fork_connections_device_a_id")
