"""Add the two times of an apply job's unanswered fire-time checks.

Issue #2254. A due job whose creator or reservation could not be checked was ended
`skipped`. It now goes back to `pending` and is tried again, up to a bound:

- `check_unanswered_since`: when the first try whose check was not answered was claimed;
  the bound is measured from it.
- `check_unanswered_at`: when the latest such try was claimed; waiting jobs take turns
  by it.

Both are null for every existing row. No row is read or rewritten: a job already
recorded as skipped keeps its status and its reason. The downgrade drops both columns; a
job waiting then is tried again as if for the first time.

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-23 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None
_COLUMNS = ("check_unanswered_since", "check_unanswered_at")


def upgrade() -> None:
    for name in _COLUMNS:
        op.add_column(
            "device_config_apply_jobs",
            sa.Column(name, sa.DateTime(timezone=True), nullable=True),
            schema=_schema,
        )


def downgrade() -> None:
    for name in reversed(_COLUMNS):
        op.drop_column("device_config_apply_jobs", name, schema=_schema)
