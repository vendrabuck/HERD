"""Every stored recipe run follows the field type rule (DYN-CTX-7).

A recipe step's run holds what the step returned, its `field_data` treated by the template's
field types (DYN-CTX-6). A template is a row of inventory, which a migration here may not read,
so this revision writes the form the rule has for a template that does not name its fields:

- `field_data` that is an object keeps its keys, and each value becomes `***REDACTED***`;
- `field_data` that is anything else becomes `***REDACTED***`;
- an output that is not an object, or cannot be read as JSON, becomes the JSON text
  `"***REDACTED***"`.

Every other key of an output (`success`, `instance_ref`, `error`) is kept, and no other column
is written. An instance device's own `field_data` is a row of inventory and is not touched.

A recipe step's run is one of

- action `create_instance` or `destroy_instance`, which only a recipe has;
- a driver known to be a recipe, whatever the action: one with a run of initiator
  `dynamic_instance`, or a successful run of either action. That finds the `login`, `logout`,
  and `status` runs, those on an instance device included.

Every other run is left as it is. Rows are read 500 at a time in id order, and only those
whose text can need the change; a row is written only when its text changes, by its id. No
table lock is taken. One line logs how many rows were written, with the action
`recipe_run_outputs_follow_the_rule`.

A fresh database runs no migration (`create_all_and_stamp`) and has no runs. This revision reads
and writes `execution_runs` alone, by columns it has had since 0027.

Downgrade: a no-op; the rows are ordinary ones. A second upgrade changes no row this one wrote.

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-30 00:00:00.000000
"""

import json
import logging
import os

import sqlalchemy as sa
from alembic import op

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None

logger = logging.getLogger(__name__)

# execution_service.REDACTED_IN_RUN as it stands at this revision.
REDACTED = "***REDACTED***"
RECIPE_ACTIONS = ("create_instance", "destroy_instance")
BATCH = 500

_runs = sa.table(
    "execution_runs",
    sa.column("id", sa.Uuid()),
    sa.column("driver_id", sa.Uuid()),
    sa.column("action", sa.String()),
    sa.column("status", sa.String()),
    sa.column("initiator", sa.String()),
    sa.column("output", sa.Text()),
    schema=_schema,
)


def output_by_the_rule(text: str) -> str:
    """The stored output `text` in the form the module docstring gives."""
    try:
        output = json.loads(text)
        if not isinstance(output, dict):
            return json.dumps(REDACTED)
        if "field_data" not in output:
            return text
        returned = output["field_data"]
        ruled = dict.fromkeys(returned, REDACTED) if isinstance(returned, dict) else REDACTED
        return json.dumps({**output, "field_data": ruled})
    except (ValueError, RecursionError):
        return json.dumps(REDACTED)


def _recipe_outputs():
    """The id and output of each recipe step's run whose output can need the change."""
    recipes = sa.select(_runs.c.driver_id).where(
        sa.or_(
            _runs.c.initiator == "dynamic_instance",
            sa.and_(_runs.c.action.in_(RECIPE_ACTIONS), _runs.c.status == "SUCCESS"),
        )
    )
    return (
        sa.select(_runs.c.id, _runs.c.output)
        .where(
            sa.or_(_runs.c.action.in_(RECIPE_ACTIONS), _runs.c.driver_id.in_(recipes)),
            sa.or_(_runs.c.output.like('%"field_data"%'), _runs.c.output.not_like("{%")),
        )
        .order_by(_runs.c.id)
        .limit(BATCH)
    )


def rewrite_outputs(bind) -> int:
    """Write the rule's form on every recipe step's run; how many rows changed."""
    written, page = 0, _recipe_outputs()
    while rows := bind.execute(page).all():
        for run_id, text in rows:
            ruled = output_by_the_rule(text)
            if ruled != text:
                bind.execute(_runs.update().where(_runs.c.id == run_id).values(output=ruled))
                written += 1
        page = _recipe_outputs().where(_runs.c.id > rows[-1].id)
    return written


def upgrade() -> None:
    written = rewrite_outputs(op.get_bind())
    logger.info(
        "Recipe run outputs written in the form of the field type rule: %d",
        written,
        extra={"action": "recipe_run_outputs_follow_the_rule", "rows": written},
    )


def downgrade() -> None:
    pass
