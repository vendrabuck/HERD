"""device_plans: where a plan from a table came from, and the counts the list shows (#2608).

The new counts are filled in for the plans already stored, open and confirmed, from their own
`rows` and `results`. Nothing that a plan's fingerprint covers is changed: `source_table` is
null for each of them, and the fingerprint leaves a null one out.

On existing data: the update rewrites each stored plan once. The locks, at most ACCESS
EXCLUSIVE on `device_plans`, are held to the end of this service's upgrade transaction.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-31 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None
_table = f"{_schema}.device_plans" if _schema else "device_plans"

_NEW = ("source_table", "device_count", "refused_count", "outcome_counts", "looked_up_to")


def upgrade() -> None:
    op.add_column("device_plans", sa.Column("source_table", sa.JSON, nullable=True), schema=_schema)
    op.add_column(
        "device_plans", sa.Column("outcome_counts", sa.JSON, nullable=True), schema=_schema
    )
    for name in ("device_count", "refused_count", "looked_up_to"):
        op.add_column("device_plans", sa.Column(name, sa.Integer, nullable=True), schema=_schema)
    op.execute(
        f"""
        UPDATE {_table} SET
            looked_up_to = 0,
            device_count = json_array_length(rows),
            refused_count = (
                SELECT count(*) FROM json_array_elements(rows) AS r(row)
                WHERE r.row ->> 'refused' IS NOT NULL
            ),
            outcome_counts = CASE WHEN results IS NOT NULL THEN (
                SELECT coalesce(json_object_agg(ended.outcome, ended.times), '{{}}'::json)
                FROM (
                    SELECT result.value ->> 'outcome' AS outcome, count(*) AS times
                    FROM json_each(results) AS result
                    GROUP BY 1
                ) AS ended
            ) END
        """
    )
    for name in ("device_count", "refused_count", "looked_up_to"):
        op.alter_column("device_plans", name, nullable=False, schema=_schema)


def downgrade() -> None:
    for name in _NEW:
        op.drop_column("device_plans", name, schema=_schema)
