"""Add partial indexes on the live rows of dynamic_instances, by template and by hypervisor.

Issues #2004 and #2005: inventory asks execution, before a dynamic template's driver or
hypervisor change, a template delete, or a hypervisor delete commits, how many live
(`CREATING` or `ACTIVE`) ledger rows name that template or that hypervisor
(`GET /internal/dynamic-instances/live-count`). `DESTROYED` rows are kept as history and
are the bulk of the table, so the count reads these two indexes, whose predicate is the
live statuses, and costs in proportion to the live rows, not to the table's history.

Purely additive. Bare op.create_index is safe on upgraded-in-place stacks
(herd_common.schema_init.create_all_and_stamp skips create_all on a stamped schema).

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-11 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None

_LIVE_PREDICATE = "status IN ('CREATING', 'ACTIVE')"

_INDEXES = (
    ("ix_dynamic_instances_live_template", "template_id"),
    ("ix_dynamic_instances_live_hypervisor", "hypervisor_id"),
)


def upgrade() -> None:
    for name, column in _INDEXES:
        op.create_index(
            name,
            "dynamic_instances",
            [column],
            schema=_schema,
            postgresql_where=sa.text(_LIVE_PREDICATE),
        )


def downgrade() -> None:
    for name, _column in _INDEXES:
        op.drop_index(name, table_name="dynamic_instances", schema=_schema)
