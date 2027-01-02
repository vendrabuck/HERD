"""Create `instance_requests`: the dynamic requests devices were asked for, and which are closed.

Issue #2674 (INV-DYN-16). It starts empty: a device stored before gets its request's row when
the request is closed. The downgrade drops the table.

Revision ID: 0031
Revises: 0030
Create Date: 2027-01-02 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.create_table(
        "instance_requests",
        sa.Column("request_id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_table("instance_requests", schema=_schema)
