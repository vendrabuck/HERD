"""Add `devices.current_config_applied_at`: when the current configuration was applied.

Issue #2296 (CFG-APPLY-6). The outcome of an apply can now be learned after a newer one
was recorded, so the current-version pointer moves only to a run that started later. Null
for every existing row, which any apply may replace. The downgrade drops the column.

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-23 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.add_column(
        "devices",
        sa.Column("current_config_applied_at", sa.DateTime(timezone=True), nullable=True),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_column("devices", "current_config_applied_at", schema=_schema)
