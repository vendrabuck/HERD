"""Add the table status_write_counter (RES-HOLD-14).

One row, the number of the last device status write reservations has handed out. The first
write makes the row, so the table starts empty and nothing is rewritten.

Old code beside new code: a process that predates this revision numbers no write, and
inventory judges only numbered ones. Stop it before a new one starts.

Downgrade drops the table. Inventory keeps the numbers it was told, so a later upgrade
starts below them; a write inventory leaves out for that moves the counter up to the number
it met, and is made again.

Revision ID: 0029
Revises: 0028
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
    op.create_table(
        "status_write_counter",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("last_number", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_table("status_write_counter", schema=_schema)
