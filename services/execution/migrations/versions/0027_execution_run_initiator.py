"""Record what started each execution run (issue #1937, CFG-RUN-10).

Upgrade: adds `execution_runs.initiator`, NOT NULL and held by the CHECK constraint
`ck_execution_runs_initiator` to the nine values of `RunInitiator`, and
`execution_runs.retried_by`, a nullable UUID (the admin whose retry started a run).
Every existing row gets the initiator its shape proves, in one UPDATE, the first
matching case winning:

- `user_id` the nil UUID and `reservation_id` NULL: `health_poll`. Before this revision
  only the health poll wrote the nil UUID without a reservation (the device check, the
  other run with no reservation, records the user its caller names, and nothing in the
  product calls it).
- `user_id` the nil UUID and a `reservation_id`: `wiring`, the consumer's only other
  nil-UUID writer, which always passes the reservation.
- `dedupe_key` NOT NULL: `dynamic_instance`; only a dynamic-instance create wrote it.
- every other row: `unknown`. A manual execute, a call made with an API token, a
  scheduled apply, a retry, a device check, and a dynamic-instance teardown or orphan
  destroy step look alike in this schema's rows, and the one link from a scheduled
  apply to its run is in inventory's schema, which a migration here may not read.

`retried_by` stays NULL on every existing row: no row records who retried it.

Downgrade: drops the constraint and both columns; the values are lost.

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-09 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None

NIL_USER = "00000000-0000-0000-0000-000000000000"

# Frozen here, not imported from the model: a migration states the values it wrote.
INITIATORS = (
    "user",
    "api_token",
    "scheduled_apply",
    "retry",
    "health_poll",
    "device_check",
    "wiring",
    "dynamic_instance",
    "unknown",
)
INITIATOR_CHECK = "initiator IN ({})".format(", ".join(f"'{v}'" for v in INITIATORS))


def _runs():
    return sa.table(
        "execution_runs",
        sa.column("user_id", sa.Uuid()),
        sa.column("reservation_id", sa.Uuid()),
        sa.column("dedupe_key", sa.String(128)),
        sa.column("initiator", sa.String(32)),
        schema=_schema,
    )


def upgrade() -> None:
    op.add_column(
        "execution_runs",
        sa.Column("initiator", sa.String(length=32), nullable=True),
        schema=_schema,
    )
    op.add_column(
        "execution_runs",
        sa.Column("retried_by", sa.Uuid(), nullable=True),
        schema=_schema,
    )
    runs = _runs()
    nil = sa.literal(NIL_USER, sa.Uuid())
    op.execute(
        runs.update().values(
            initiator=sa.case(
                (
                    sa.and_(runs.c.user_id == nil, runs.c.reservation_id.is_(None)),
                    "health_poll",
                ),
                (
                    sa.and_(runs.c.user_id == nil, runs.c.reservation_id.is_not(None)),
                    "wiring",
                ),
                (runs.c.dedupe_key.is_not(None), "dynamic_instance"),
                else_="unknown",
            )
        )
    )
    op.alter_column(
        "execution_runs",
        "initiator",
        existing_type=sa.String(length=32),
        nullable=False,
        schema=_schema,
    )
    op.create_check_constraint(
        "ck_execution_runs_initiator",
        "execution_runs",
        INITIATOR_CHECK,
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_execution_runs_initiator", "execution_runs", type_="check", schema=_schema
    )
    op.drop_column("execution_runs", "retried_by", schema=_schema)
    op.drop_column("execution_runs", "initiator", schema=_schema)
