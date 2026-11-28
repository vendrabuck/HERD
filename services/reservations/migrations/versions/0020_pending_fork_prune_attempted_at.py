"""Add reservations.pending_fork_prune_attempted_at.

Issue #1528: the pending fork-prune reconciler took the 20 marked rows with the
oldest updated_at each tick. A row whose prune keeps failing is never written, so its
updated_at never moves, and twenty such rows held every batch and starved every newer
marker. The reconciler now stamps this column with the tick's time on each row it
selects, before it handles the row, and orders by it, never-stamped rows first, so a
row that keeps failing goes to the back of the queue. The stamp leaves updated_at
alone: updated_at keeps meaning the last change a user could see.

A nullable column add with no default, so every existing row reads NULL and counts as
never attempted; the create_all-vs-migration hazard (issue #419) does not apply. No
index: the selection's `pending_fork_prune_device_ids IS NOT NULL` filter had none
before this revision either, so the per-tick query stays one sequential scan of the
table and a top-20 sort of the marked rows.

Revision ID: 0020
Revises: 0019
Create Date: 2026-11-28 00:00:00.000000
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
    op.add_column(
        "reservations",
        sa.Column("pending_fork_prune_attempted_at", sa.DateTime(timezone=True), nullable=True),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_column("reservations", "pending_fork_prune_attempted_at", schema=_schema)
