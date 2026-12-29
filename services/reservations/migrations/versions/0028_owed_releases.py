"""Add the table owed_releases (RES-HOLD-12).

One row per reservation and device whose status in inventory is still to be set back to
AVAILABLE. The transaction that ends a hold writes it; the release deletes it.

An empty table, so nothing is rewritten and no lock is held on another table. A device
that was left RESERVED before this revision has no row: docs/OPERATIONS.md, "Devices left
RESERVED with no reservation", finds those.

Old code beside new code: a process that predates this revision writes no row, so a
release that fails there is not repeated.

Downgrade drops the table with what is still owed in it.

Revision ID: 0028
Revises: 0027
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.create_table(
        "owed_releases",
        sa.Column("reservation_id", sa.Uuid(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("owed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("tried_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("refusals", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("reservation_id", "device_id"),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_table("owed_releases", schema=_schema)
