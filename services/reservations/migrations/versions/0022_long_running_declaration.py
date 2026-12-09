"""Add reservations.long_running_declared_at and reservations.long_running_note.

Issue #1943: a reservation's holder can declare that it is running a long unattended
test (a soak, a traffic run, a reboot loop driven from outside HERD), so a reservation
busy on purpose is never shown as one nobody uses. `long_running_declared_at` is when
the holder first declared it; `long_running_note` is the holder's optional note, at
most 200 characters. Both NULL means not declared. Only the holder's two routes,
`PUT` and `DELETE /{id}/long-running`, write them (RES-LONGRUN-1 to RES-LONGRUN-5).

Two nullable column adds with no default, so every existing row reads NULL in both,
which is "not declared", and no row is rewritten. No index: nothing filters or sorts
by either column. The downgrade drops both columns and with them any declaration.

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-09 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.add_column(
        "reservations",
        sa.Column("long_running_declared_at", sa.DateTime(timezone=True), nullable=True),
        schema=_schema,
    )
    op.add_column(
        "reservations",
        sa.Column("long_running_note", sa.String(length=200), nullable=True),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_column("reservations", "long_running_note", schema=_schema)
    op.drop_column("reservations", "long_running_declared_at", schema=_schema)
