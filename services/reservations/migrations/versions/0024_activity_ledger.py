"""Add the activity ledger: device_activity_hours and activity_ledger_start.

Issue #1944: reservations records which booked devices were acted on through HERD, by
UTC hour, from the `device.activity` events execution stages for a counted run.
`device_activity_hours` holds one row per (reservation, device, hour) with the first
and the last event of that hour; its primary key leads with `reservation_id`, a
foreign key to `reservations.id` in this schema with ON DELETE CASCADE, and
`ix_device_activity_hours_hour_start` serves a report over a window of hours.
`activity_ledger_start` holds one row, id 1, the instant this upgrade ran
(`CURRENT_TIMESTAMP`, the transaction's start on PostgreSQL): every activity answer
gives it as `since`, since the ledger has no rows from before it and nothing can fill
them (the outboxes and streams keep seven days and no event was staged before this
release).

Two new tables, so no existing row is read or rewritten. The downgrade drops both
tables and every row in them; a later upgrade writes a new start, so the figures then
count from the new start only.

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-09 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def _qualified(table: str) -> str:
    return f"{_schema}.{table}" if _schema else table


def upgrade() -> None:
    op.create_table(
        "device_activity_hours",
        sa.Column("reservation_id", sa.Uuid(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("hour_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("first_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["reservation_id"], [f"{_qualified('reservations')}.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("reservation_id", "device_id", "hour_start"),
        schema=_schema,
    )
    op.create_index(
        "ix_device_activity_hours_hour_start",
        "device_activity_hours",
        ["hour_start"],
        schema=_schema,
    )
    op.create_table(
        "activity_ledger_start",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_activity_ledger_start_one_row"),
        sa.PrimaryKeyConstraint("id"),
        schema=_schema,
    )
    op.execute(
        f"INSERT INTO {_qualified('activity_ledger_start')} (id, started_at)"
        " VALUES (1, CURRENT_TIMESTAMP)"
    )


def downgrade() -> None:
    op.drop_table("activity_ledger_start", schema=_schema)
    op.drop_index(
        "ix_device_activity_hours_hour_start",
        table_name="device_activity_hours",
        schema=_schema,
    )
    op.drop_table("device_activity_hours", schema=_schema)
