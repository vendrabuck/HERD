"""Add reservations.booked_topology_version_id (issue #2553, RES-TOPO-9).

The topology version a booking was judged by, stored in the INSERT of a booking that starts at
once and names the revision its caller saw. Every step that makes the reservation's fork
makes it from this version: the create itself, the provision result of a booking with dynamic
instances, the sweep's backstop, and the first read of the fork.

Nullable with no default and no backfill. NULL means the fork is made from the topology as it
is stored at that moment, which is what every row from before this revision had: the version
those were judged by was never kept. No row is rewritten and no index is added, since the
column is read by the row's id only.

Old code beside new code: a process that predates this revision stores no version and sends
none, so its bookings behave as before.

Downgrade drops the column, and with it the versions of the reservations whose fork is not
made yet: theirs is then made from the newest one.

Revision ID: 0030
Revises: 0029
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.add_column(
        "reservations",
        sa.Column("booked_topology_version_id", sa.Uuid(as_uuid=True), nullable=True),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_column("reservations", "booked_topology_version_id", schema=_schema)
