"""Add `fork_canvas_marks` (issues #2425 and #2426, TOPO-ORDER-1).

One row per fork and page session: the number of the newest canvas of that session the
fork has stored. A write of the same session with a lower number is refused.

The table starts empty and no other table changes, so a fork made before this revision
keeps its draft, wiring, and versions, and its first numbered write adds the first mark.
Cabling code from before this revision ignores the table.

Downgrade drops the table: writes are then taken in the order they arrive.

Revision ID: 0018
Revises: 0017
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None
_fork_fk = f"{_schema}.reservation_fork.id" if _schema else "reservation_fork.id"


def upgrade() -> None:
    op.create_table(
        "fork_canvas_marks",
        sa.Column(
            "fork_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey(_fork_fk, ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("session_id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("raised_at", sa.DateTime(timezone=True), nullable=False),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_table("fork_canvas_marks", schema=_schema)
