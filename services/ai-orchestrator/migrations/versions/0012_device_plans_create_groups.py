"""device_plans: a plan that creates device groups for its devices (issue #2622).

`new_groups` holds the groups such a plan creates, and `group_count` their number, which the
list shows. No stored row is rewritten: each plan stored before creates no group, which null
and the default of 0 say, and the fingerprint leaves a null `new_groups` out.

The table before has no place for a plan that creates groups. Going back deletes the ones
nobody confirmed, which are kept for a day only, and refuses while a confirmed one is stored: it
is the record of who created which group and how that ended (ADR 0020, ADM-5), and only an
operator can decide that it may go.

Revision ID: 0012
Revises: 0011
Create Date: 2027-01-02 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None
_table = f"{_schema}.device_plans" if _schema else "device_plans"


def upgrade() -> None:
    op.add_column("device_plans", sa.Column("new_groups", sa.JSON, nullable=True), schema=_schema)
    op.add_column(
        "device_plans",
        sa.Column("group_count", sa.Integer, nullable=False, server_default="0"),
        schema=_schema,
    )


def downgrade() -> None:
    # A confirm that commits between the count and the delete would lose its plan: whoever writes
    # is waited for here, and nobody writes until this ends.
    if op.get_bind().dialect.name == "postgresql":
        op.execute(f"LOCK TABLE {_table} IN ACCESS EXCLUSIVE MODE")
    confirmed = f"SELECT count(*) FROM {_table} WHERE new_groups IS NOT NULL AND state <> 'open'"
    if count := op.get_bind().execute(sa.text(confirmed)).scalar():
        raise RuntimeError(
            f"{count} confirmed plan(s) in {_table} created device groups, and the table before "
            "revision 0012 has no place for them. Nothing was changed. They are the record of who "
            f"created which group. Keep a copy, delete them (DELETE FROM {_table} WHERE "
            "new_groups IS NOT NULL), and run the downgrade again."
        )
    op.execute(f"DELETE FROM {_table} WHERE new_groups IS NOT NULL")
    op.drop_column("device_plans", "group_count", schema=_schema)
    op.drop_column("device_plans", "new_groups", schema=_schema)
