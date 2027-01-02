"""Add what execution last said about a reservation's instances, and why it failed.

Issue #2584 (RES-SWEEP-6, RES-PROGRESS-1, RES-PROGRESS-5). The dynamic provisioning
timeout is measured from `provision_progress_at`, the last sign of work heard from
execution, in place of the moment of the booking. `provision_signed_at`,
`provision_stage` and `provision_made` hold what the newest event that named the
reservation said, and `provision_failure` the fixed code of why it failed.

Nothing is filled in. A row that is PENDING_PROVISION at the upgrade is measured from
`provision_started_at`, as before, until the first sign for it arrives.

Downgrade drops the columns: a waiting reservation is then measured from its booking again,
and the stored reasons are lost.

Revision ID: 0031
Revises: 0030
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
    for column in (
        sa.Column("provision_progress_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provision_signed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provision_stage", sa.String(20), nullable=True),
        sa.Column("provision_made", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("provision_failure", sa.String(40), nullable=True),
    ):
        op.add_column("reservations", column, schema=_schema)


def downgrade() -> None:
    for name in (
        "provision_failure",
        "provision_made",
        "provision_stage",
        "provision_signed_at",
        "provision_progress_at",
    ):
        op.drop_column("reservations", name, schema=_schema)
