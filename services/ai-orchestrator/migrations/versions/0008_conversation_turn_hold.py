"""The hold of a running turn on its conversation (issue #2557).

Two nullable columns; every stored conversation is held by no turn, which is what an
instance that has just started finds.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-31 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.add_column(
        "assistant_conversations",
        sa.Column("turn_id", sa.Uuid(as_uuid=True), nullable=True),
        schema=_schema,
    )
    op.add_column(
        "assistant_conversations",
        sa.Column("turn_held_until", sa.DateTime(timezone=True), nullable=True),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_column("assistant_conversations", "turn_held_until", schema=_schema)
    op.drop_column("assistant_conversations", "turn_id", schema=_schema)
