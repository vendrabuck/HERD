"""Add `define_records` to vlan_assignments: what is known of each create_vlan that an
allocation is still owed, by switch id (WIRE-VLAN-15).

Every existing row stays NULL, which reads as "never asked": the retry tick then creates the
VLAN where a live reservation's allocation names a switch that does not have it, attempts
counted from zero. The column has no default, so PostgreSQL adds it without rewriting the table,
and a replica of the release before, which does not know it, can go on adding rows. The downgrade
drops the column.

Revision ID: 0040
Revises: 0039
Create Date: 2027-01-02 12:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0040"
down_revision = "0039"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.add_column(
        "vlan_assignments",
        sa.Column("define_records", sa.JSON(), nullable=True),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_column("vlan_assignments", "define_records", schema=_schema)
