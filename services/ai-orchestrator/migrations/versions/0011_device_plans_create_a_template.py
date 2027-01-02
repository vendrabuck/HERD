"""device_plans: a plan that creates the template it is for (issue #2622).

`new_template` holds the template such a plan creates. It stands in the place of `template_id`
and `template_updated_at`, which are then null, and a constraint asks for exactly one of the
two. `topology_type` is null while such a plan holds no devices. No stored row is touched: each
plan stored before names a template, and keeps it.

The table before has no place for a plan that creates a template. Going back deletes the ones
nobody confirmed, which are kept for a day only, and refuses while a confirmed one is stored: it
is the record of who created a template and how that ended (ADR 0020, ADM-5), and only an
operator can decide that it may go.

Revision ID: 0011
Revises: 0010
Create Date: 2027-01-01 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None
_table = f"{_schema}.device_plans" if _schema else "device_plans"

_CHECK = "ck_device_plans_one_template"
_NULL_NOW = {"template_id": sa.Uuid, "template_updated_at": sa.Text, "topology_type": sa.Text}


def upgrade() -> None:
    op.add_column("device_plans", sa.Column("new_template", sa.JSON, nullable=True), schema=_schema)
    for name, kind in _NULL_NOW.items():
        op.alter_column("device_plans", name, existing_type=kind(), nullable=True, schema=_schema)
    op.create_check_constraint(
        _CHECK,
        "device_plans",
        "(template_id IS NULL) = (new_template IS NOT NULL)",
        schema=_schema,
    )


def downgrade() -> None:
    # A confirm that commits between the count and the delete would lose its plan: whoever writes
    # is waited for here, and nobody writes until this ends.
    if op.get_bind().dialect.name == "postgresql":
        op.execute(f"LOCK TABLE {_table} IN ACCESS EXCLUSIVE MODE")
    confirmed = f"SELECT count(*) FROM {_table} WHERE new_template IS NOT NULL AND state <> 'open'"
    if count := op.get_bind().execute(sa.text(confirmed)).scalar():
        raise RuntimeError(
            f"{count} confirmed plan(s) in {_table} created a template, and the table before "
            "revision 0011 has no place for them. Nothing was changed. They are the record of who "
            f"created which template. Keep a copy, delete them (DELETE FROM {_table} WHERE "
            "new_template IS NOT NULL), and run the downgrade again."
        )
    op.drop_constraint(_CHECK, "device_plans", type_="check", schema=_schema)
    op.execute(f"DELETE FROM {_table} WHERE new_template IS NOT NULL")
    for name, kind in _NULL_NOW.items():
        op.alter_column("device_plans", name, existing_type=kind(), nullable=False, schema=_schema)
    op.drop_column("device_plans", "new_template", schema=_schema)
