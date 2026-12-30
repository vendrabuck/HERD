"""Add `devices.status_write_number`: the newest status write applied to the device.

Issue #2533 (INV-STATUS-15). Reservations numbers its status writes, and a write that is
older than the newest one inventory has applied to a device changes nothing there. Zero for
every existing row, so the first numbered write is always the newest.

One column with a constant default, so no row is rewritten and the table's lock is held only
for the catalog change. The downgrade drops the column; after an upgrade that follows it the
numbers start again at zero, and the next numbered write is taken.

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-30 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.add_column(
        "devices",
        sa.Column("status_write_number", sa.BigInteger(), nullable=False, server_default="0"),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_column("devices", "status_write_number", schema=_schema)
