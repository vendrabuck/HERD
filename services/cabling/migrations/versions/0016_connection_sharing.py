"""Add `connections.sharing` (ADR 0019 phase 1, BB-SHARE-3).

A connection is `exclusive` (one active reservation at a time, the only behavior
before this revision) or `shared` (a recorded trunk between two Layer 2 switches
that many active reservations use at once). The column is NOT NULL with the server
default `exclusive`, so every existing row reads `exclusive` after the upgrade and a
writer that names no value gets `exclusive`. The model declares the same type,
nullability, and server default, so a fresh `create_all` schema and an upgraded one
match (the migration parity suite compares the two).

Adding a NOT NULL column with a constant default is a catalog-only change on
Postgres 11 and later: no row is rewritten.

Revision ID: 0016
Revises: 0015
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.add_column(
        "connections",
        sa.Column("sharing", sa.String(16), nullable=False, server_default="exclusive"),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_column("connections", "sharing", schema=_schema)
