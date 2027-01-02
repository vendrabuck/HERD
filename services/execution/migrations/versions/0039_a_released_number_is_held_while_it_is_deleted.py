"""Add `number_held_until` to vlan_assignments: until when a RELEASED allocation's number
still counts as in use, because its VLAN is being deleted from a switch (WIRE-VLAN-14).

Every row starts NULL: no delete of a pass from before the upgrade is waited for. The column
has no default, so PostgreSQL adds it without rewriting the table, and the partial index, of
the rows that hold a number, starts empty. The downgrade drops both.

Revision ID: 0039
Revises: 0038
Create Date: 2027-01-02 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None
_INDEX = "ix_vlan_assignments_number_held"


def upgrade() -> None:
    op.add_column(
        "vlan_assignments",
        sa.Column("number_held_until", sa.DateTime(timezone=True), nullable=True),
        schema=_schema,
    )
    op.create_index(
        _INDEX,
        "vlan_assignments",
        ["number_held_until"],
        schema=_schema,
        postgresql_where=sa.text("number_held_until IS NOT NULL"),
        sqlite_where=sa.text("number_held_until IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index(_INDEX, table_name="vlan_assignments", schema=_schema)
    op.drop_column("vlan_assignments", "number_held_until", schema=_schema)
