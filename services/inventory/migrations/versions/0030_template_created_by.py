"""Add `device_templates.created_by`: the account that created the template.

Issue #2621 (INV-TPL-30). Null for every template stored before: nothing says who created
one. The downgrade drops the column.

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-31 00:00:00.000000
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
        "device_templates",
        sa.Column("created_by", sa.Uuid(as_uuid=True), nullable=True),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_column("device_templates", "created_by", schema=_schema)
