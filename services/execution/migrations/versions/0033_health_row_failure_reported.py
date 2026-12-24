"""Add failure_reported to device_health_status.

Issue #2329. A recovery event was staged by every good poll that followed a failed one,
also when no bad_news had been sent for the failure. Whether it was sent cannot be read
from consecutive_failures, since the threshold can change and notifications can be off
in between, so the poll that stages bad_news now records it here.

Every existing row gets NULL, "not recorded": the earlier release sent bad_news at the
threshold, a setting this migration does not know, so the row's next poll settles it with
the settings in force. The server default is set after the column is added, so it applies
to new rows only. A device whose failure was reported before the upgrade therefore still
gets its recovery.

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-24 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.add_column(
        "device_health_status",
        sa.Column("failure_reported", sa.Boolean(), nullable=True),
        schema=_schema,
    )
    op.alter_column(
        "device_health_status", "failure_reported", server_default=sa.false(), schema=_schema
    )


def downgrade() -> None:
    op.drop_column("device_health_status", "failure_reported", schema=_schema)
