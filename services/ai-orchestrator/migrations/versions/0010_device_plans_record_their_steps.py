"""device_plans: each step a confirm sends, recorded before it is sent (issue #2622).

A new column, null in every stored row: a plan confirmed before has one step, its import,
which its `confirmed_at` marks. No stored row is touched.

Revision ID: 0010
Revises: 0009
Create Date: 2027-01-01 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.add_column("device_plans", sa.Column("steps", sa.JSON, nullable=True), schema=_schema)


def downgrade() -> None:
    op.drop_column("device_plans", "steps", schema=_schema)
