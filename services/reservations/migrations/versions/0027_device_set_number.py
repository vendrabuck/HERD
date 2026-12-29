"""Add reservations.device_set_number (RES-FORK-28).

The number of the reservation's device set. It goes up with every change of the set, in
the transaction that changes it, and every call to cabling that depends on the set
carries it.

One column with a constant default, so no row is rewritten and the table's lock is held
only for the catalog change. Every existing row reads 0, which is a number like any
other: cabling has been told none for it yet.

Old code beside new code: only a process of this revision on raises the number. Stop one
that predates it before a new one starts.

Downgrade drops the column. Cabling keeps the numbers it was told, so a later upgrade
starts below them; the first refused call raises the reservation's number past cabling's.

Revision ID: 0027
Revises: 0026
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.add_column(
        "reservations",
        sa.Column("device_set_number", sa.Integer(), nullable=False, server_default="0"),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_column("reservations", "device_set_number", schema=_schema)
