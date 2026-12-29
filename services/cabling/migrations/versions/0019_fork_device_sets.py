"""Add `fork_device_sets` (TOPO-ORDER-3).

One row per reservation: the highest number of its device set that cabling was told. A
write that carries a lower one is refused.

The table starts empty and no other table changes. A reservation gets its row with the
first write or edit that carries a number, so a fork made before this revision keeps its
draft, wiring, and versions. The row is keyed by the reservation, whose table is another
service's, so it has no foreign key. Cabling code from before this revision ignores the
table.

Downgrade drops the table: writes are then taken whatever device set they were made for.

Revision ID: 0019
Revises: 0018
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.create_table(
        "fork_device_sets",
        sa.Column("reservation_id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("number", sa.Integer(), nullable=False),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_table("fork_device_sets", schema=_schema)
