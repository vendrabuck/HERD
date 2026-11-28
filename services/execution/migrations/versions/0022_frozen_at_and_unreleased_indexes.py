"""Add reservation_wiring_state.frozen_at and an unreleased-rows index per wiring ledger.

Issue #1501, the owner's piece 4: the background retry tick reports, in one bounded
warning per tick, a frozen reservation that still holds a wiring row that is not
RELEASED more than a fixed threshold after its wiring was frozen
(app/services/frozen_wiring.py). That needs two things the schema did not have.

- `reservation_wiring_state.frozen_at`, the time `frozen` first became true. Nullable
  with no backfill: a row frozen before this column existed keeps NULL, which the
  warning reads as frozen longer ago than any threshold, so wiring an older reservation
  left unsettled is reported on the first tick after the upgrade.
- A partial index on `reservation_id` WHERE `status <> 'RELEASED'` on each of
  l1_connection_assignments, l2_port_assignments, vlan_assignments, and
  route_assignments. The ledgers keep their RELEASED rows as the audit trail, so they
  grow without bound; the warning's per-tick read goes through these indexes and costs
  in proportion to the rows that are not RELEASED (the live wiring plus whatever is
  stuck), not to the tables' history.

Purely additive. Bare op.add_column and op.create_index are safe on upgraded-in-place
stacks (herd_common.schema_init.create_all_and_stamp skips create_all on a stamped
schema).

Revision ID: 0022
Revises: 0021
Create Date: 2026-11-28 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None

_LEDGERS = (
    "l1_connection_assignments",
    "l2_port_assignments",
    "vlan_assignments",
    "route_assignments",
)


def _index_name(table: str) -> str:
    return f"ix_{table}_unreleased_reservation"


def upgrade() -> None:
    op.add_column(
        "reservation_wiring_state",
        sa.Column("frozen_at", sa.DateTime(timezone=True), nullable=True),
        schema=_schema,
    )
    for table in _LEDGERS:
        op.create_index(
            _index_name(table),
            table,
            ["reservation_id"],
            schema=_schema,
            postgresql_where=sa.text("status <> 'RELEASED'"),
        )


def downgrade() -> None:
    for table in _LEDGERS:
        op.drop_index(_index_name(table), table_name=table, schema=_schema)
    op.drop_column("reservation_wiring_state", "frozen_at", schema=_schema)
