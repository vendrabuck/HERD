"""Add claimed_until to device_health_status.

Issue #2276. A registry refresh pulls closer the next poll of a device whose interval was
shortened, and must not do that to a row whose poll is running. A claim pushes
next_poll_at five minutes ahead, which looks like the schedule of any device polled every
five minutes, so nothing in the row said that a poll was running. The claim now writes the
same time here, and the poll clears it when it writes its outcome.

Additive and nullable: NULL means that no poll is running, which is what every existing
row means but for one whose poll is running while the service is upgraded.

No revision 0031 stands between: it was held for pull request #2355, open beside this one.
A revision merged after this one goes after 0033, whatever its number. Put in front of
this one, it would never run on a database that is already at 0033.

Revision ID: 0032
Revises: 0030
Create Date: 2026-12-24 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0032"
down_revision = "0030"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.add_column(
        "device_health_status",
        sa.Column("claimed_until", sa.DateTime(timezone=True), nullable=True),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_column("device_health_status", "claimed_until", schema=_schema)
