"""Add `revision` to the three wiring ledgers: how many times a row was written.

Issue #2577 (WIRE-CLAIM-12). A retry pass reads its rows, then the reservation's fork, and
settles a build the fork does not ask for. A save that wrote the row in between read a newer
fork, and the row can hold the same status, attempts, and reason as before, so the pass
compares this number instead. Every UPDATE the service makes raises it (the column's
`onupdate` in the models).

Every row starts at 0, whatever its history: only two reads of one row are ever compared.
The column has a constant default, so PostgreSQL adds it without rewriting the table. The
downgrade drops it.

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-30 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None
_TABLES = ("l1_connection_assignments", "l2_port_assignments", "route_assignments")


def upgrade() -> None:
    for table in _TABLES:
        op.add_column(
            table,
            sa.Column("revision", sa.Integer(), nullable=False, server_default="0"),
            schema=_schema,
        )


def downgrade() -> None:
    for table in _TABLES:
        op.drop_column(table, "revision", schema=_schema)
