"""Add reservation_devices.device_name.

A reservation stored only the ids of its devices, so once a device was deleted nothing
could name it again, and execution deletes every dynamic instance device when its
reservation ends (issue #2150). Each membership now keeps the name the device had when
it joined the reservation (RES-CREATE-24), written in the transaction that writes the
membership.

One nullable column add with no default, so no row is rewritten and the table's lock is
held only for the catalog change. Every existing row reads NULL, "name not known". There
is no backfill here: the names are inventory's, and this service reads inventory over
HTTP only, never from a migration. The expiration sweep names the instance devices of
the reservations still live at the upgrade (RES-SWEEP-12).

Old code beside new code: a replica that predates the column neither reads nor writes
it. A membership it inserts has a NULL name, and one it keeps through a device edit keeps
the name it had, since its UPDATE does not list the column.

No index: nothing sorts by the column, and the sweep's `IS NULL` read starts from the
live reservations. The downgrade drops the column and every name with it; those of
devices deleted since cannot be recovered.

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-23 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.add_column(
        "reservation_devices",
        sa.Column("device_name", sa.String(255), nullable=True),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_column("reservation_devices", "device_name", schema=_schema)
