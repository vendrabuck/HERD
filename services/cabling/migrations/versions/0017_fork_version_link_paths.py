"""Add `fork_versions.link_paths` (ADR 0019 phase 1, BB-PATH-2).

A fork save or activation stores, on the version it writes, the path each link of the
canvas was wired on: a link is its two devices and its chosen ports, and its path is
the list of cables from its first end to its second. The next save keeps a link on that
path while every cable on it still exists and is still one of the fork's wires, whatever
the link's canvas edge id is now.

The column is nullable with no default. Every version written before this revision
reads NULL, and the next save of such a fork takes each link's present path from the
fork's wires instead (``ForkPathContext.legacy_kept_paths``); the version it writes
carries the stored form, so the fallback runs once per fork. Adding a nullable column
is a catalog-only change on Postgres: no row is rewritten.

Downgrade drops the column; a later upgrade brings every version back NULL, so each
fork's next save runs the fallback again.

Revision ID: 0017
Revises: 0016
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.add_column(
        "fork_versions",
        sa.Column("link_paths", sa.JSON(), nullable=True),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_column("fork_versions", "link_paths", schema=_schema)
