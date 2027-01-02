"""Add `fork_instances` (TOPO-INST-1).

One row per instance device a fork was told of: what its node stores, and whether the
reservation still holds it. Every canvas the fork stores is completed from it.

The table starts empty and no other table changes, so a fork made before this revision
keeps its draft, wiring, and versions as they are. Reservations names the instances of a
live reservation again after its own restart, which fills the table and draws them.
Cabling code from before this revision ignores the table.

Downgrade drops the table. The nodes that were drawn stay in their canvases.

Revision ID: 0020
Revises: 0019
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.create_table(
        "fork_instances",
        sa.Column(
            "fork_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey(
                f"{_schema}.reservation_fork.id" if _schema else "reservation_fork.id",
                ondelete="CASCADE",
            ),
            primary_key=True,
        ),
        sa.Column("device_id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("device", sa.JSON(), nullable=False),
        sa.Column("held", sa.Boolean(), nullable=False),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_table("fork_instances", schema=_schema)
