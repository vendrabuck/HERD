"""Converge an upgraded execution schema on the one its models build (issue #1348).

A fresh stack builds this schema with `create_all` from the models and stamps the
chain's head; a stack upgraded in place built it with this chain. The migration
parity suite (`services/common/tests/test_migration_model_parity_live_pg.py`)
compared the two and found them apart in the ways this revision removes. The
models are the target: they are what every fresh install, CI, and the gates run.

- Index names: an index the chain created by an explicit name is renamed to
  the name `index=True` gives it in the model (`ix_<schema>_<table>_<column>`).
- Server defaults: a default only the chain set is dropped. Fresh installs, every
  test stack among them, have never had one.
- `ix_vlan_assignments_fabric_status` (fabric_id, status), which migration 0002
  created and the model never declared, is dropped: no query filters allocations by
  `fabric_id` (`vlan_service` compares a row's stored fabric id in Python), so no
  query used it.

Every step is written to be a no-op on a schema the models built (the suite
replays this revision on one and requires no change), so an install that mixes
the two shapes, a fresh stack that later ran newer migrations, converges object
by object.

On existing data: renames, dropped defaults, and dropped indexes change only the
catalog and touch no row. Every lock taken here, at most ACCESS EXCLUSIVE (which
blocks the table's reads and writes), is held for the rest of this service's upgrade
transaction: `alembic upgrade head` runs every pending revision in one transaction
and commits at the end.

Revision ID: 0023
Revises: 0022
Create Date: 2026-11-30 00:00:00.000000
"""

import os

from alembic import op

revision = "0023"
down_revision = "0022"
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
        "ix_device_health_status_next_poll_at", _model_index("device_health_status_next_poll_at")
    )
    _rename_index("uq_dynamic_instances_request_id", _model_index("dynamic_instances_request_id"))
    _rename_index("ix_outbox_published_at", _model_index("outbox_published_at"))
    _drop_default("execution_command_log", "exit_status")
    _drop_default("l1_connection_assignments", "status")
    _drop_default("l1_connection_assignments", "attempts")
    _drop_default("l2_port_assignments", "status")
    _drop_default("l2_port_assignments", "attempts")
    _drop_default("route_assignments", "attempts")
    _drop_default("vlan_assignments", "defined_switch_ids")
    op.execute(f"DROP INDEX IF EXISTS {_q('ix_vlan_assignments_fabric_status')}")


def downgrade() -> None:
    op.execute(
        f"CREATE INDEX IF NOT EXISTS ix_vlan_assignments_fabric_status "
        f"ON {_q('vlan_assignments')} (fabric_id, status)"
    )
    _set_default("vlan_assignments", "defined_switch_ids", "'[]'")
    _set_default("route_assignments", "attempts", "0")
    _set_default("l2_port_assignments", "attempts", "0")
    _set_default("l2_port_assignments", "status", "'ACTIVE'")
    _set_default("l1_connection_assignments", "attempts", "0")
    _set_default("l1_connection_assignments", "status", "'ACTIVE'")
    _set_default("execution_command_log", "exit_status", "'ok'")
    _rename_index(_model_index("outbox_published_at"), "ix_outbox_published_at")
    _rename_index(_model_index("dynamic_instances_request_id"), "uq_dynamic_instances_request_id")
    _rename_index(
        _model_index("device_health_status_next_poll_at"), "ix_device_health_status_next_poll_at"
    )
