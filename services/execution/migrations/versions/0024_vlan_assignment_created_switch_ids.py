"""Add created_switch_ids to vlan_assignments (issue #1769).

The release of a VLAN allocation deleted the VLAN from every switch in
defined_switch_ids, including a switch where the VLAN existed before HERD's
create_vlan ran. This column records the switches on which create_vlan reported
that it created the VLAN; the release deletes only from those.

Every existing row gets an EMPTY list: for an allocation made before this revision
there is no record of whether HERD created its VLAN, so its VLAN is left on the
switches when it is released (the safe direction). The server default is used only
to fill the existing rows and is dropped in the same revision, so the column matches
the model (which has no server default), as migration 0023 did for
defined_switch_ids.

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-06 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.add_column(
        "vlan_assignments",
        sa.Column("created_switch_ids", sa.JSON(), nullable=False, server_default="[]"),
        schema=_schema,
    )
    op.alter_column("vlan_assignments", "created_switch_ids", server_default=None, schema=_schema)


def downgrade() -> None:
    op.drop_column("vlan_assignments", "created_switch_ids", schema=_schema)
