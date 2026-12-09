"""Add topologies.revision, the precondition of a canvas save (issue #1813).

`revision` counts the writes to one topology row: 0 when the topology is created, and
one more on every update of the row (a save, a rename, a restore, an import), through
the column's `onupdate` in the model and the save route's compare-and-swap. A canvas
save names the revision its canvas was read at (`expected_revision`), and the save is
written only while the row still holds that revision.

On existing data: every existing row gets 0, which only says that no write has been
counted yet; the first save after the upgrade is judged against it like any other.
Adding a NOT NULL column with a constant default rewrites no row on Postgres 11 and
later (the default is kept in the catalog), and takes an ACCESS EXCLUSIVE lock on the
table for the length of the catalog change, held to the end of the upgrade
transaction. Downgrade drops the column.

Revision ID: 0015
Revises: 0014
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.add_column(
        "topologies",
        sa.Column("revision", sa.Integer(), nullable=False, server_default="0"),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_column("topologies", "revision", schema=_schema)
