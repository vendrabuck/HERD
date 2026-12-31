"""device_plans table for the plans an administrator drafts and confirms (issue #2592).

A new table; no stored row is touched.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-30 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.create_table(
        "device_plans",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("person_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("person_name", sa.Text, nullable=False),
        sa.Column("from_plan_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("template_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("template_name", sa.Text, nullable=False),
        sa.Column("template_updated_at", sa.Text, nullable=False),
        sa.Column("topology_type", sa.Text, nullable=False),
        sa.Column("fields", sa.JSON, nullable=False),
        sa.Column("rows", sa.JSON, nullable=False),
        sa.Column("explanation", sa.Text, nullable=False),
        sa.Column("masked_lines", sa.JSON, nullable=False),
        sa.Column("fingerprint", sa.Text, nullable=False),
        sa.Column("state", sa.Text, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("confirmed_by", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("confirmed_by_name", sa.Text, nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("results", sa.JSON, nullable=True),
        sa.Column("problem", sa.Text, nullable=True),
        schema=_schema,
    )
    op.create_index("ix_device_plans_created_at", "device_plans", ["created_at"], schema=_schema)


def downgrade() -> None:
    op.drop_index("ix_device_plans_created_at", table_name="device_plans", schema=_schema)
    op.drop_table("device_plans", schema=_schema)
