"""Create `configure_leases`: the one configure run a device is held for.

Issue #2296 (CFG-EXEC-22). One row per device while a configure run holds it: `holder`
is that run's id and `held_until` the end of the hold. The table starts empty and no
existing row is read. The downgrade drops it; a configure then running finishes as any
other, and nothing keeps a second one off its device.

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-23 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.create_table(
        "configure_leases",
        sa.Column("device_id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("holder", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("held_until", sa.DateTime(timezone=True), nullable=False),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_table("configure_leases", schema=_schema)
