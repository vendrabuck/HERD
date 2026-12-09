"""Record what started each execution run (issue #1937, CFG-RUN-10).

Upgrade: adds `execution_runs.initiator`, NOT NULL and held by the CHECK constraint
`ck_execution_runs_initiator` to the nine values of `RunInitiator`, and
`execution_runs.retried_by`, a nullable UUID (the admin whose retry started a run).

The backfill gives an existing row a specific value only where execution's own tables
show which writer wrote it, and `unknown` everywhere else. One UPDATE, the first
matching case winning:

1. `user_id` the nil UUID and `reservation_id` NULL: `health_poll`.
2. `user_id` the nil UUID and a `reservation_id`: `wiring`.
3. a row of `dynamic_instances` with the run's `reservation_id` as its
   `reservation_id` and the run's `device_id` as its `hypervisor_id`:
   `dynamic_instance`.
4. a `dedupe_key`, and an `action` that is none of `login`, `logout`,
   `create_instance`, `destroy_instance`: `wiring`.
5. every other row: `unknown`.

The facts each case rests on, from the history of every writer of `execution_runs`
since 08212afe (the first public commit, which already holds the table, its two
writers `create_execution_run` and `run_driver_action`, and every route below):

- The nil UUID. The health poll (`health_scheduler.fire_poll`) has written its three
  runs under it with no reservation since 08212afe. The wiring consumer has written
  under it (`WIRING_SYSTEM_USER`) with the reservation on every call since 545ce3d4
  (#368, 2026-07-16). No other writer names it: the consumer's provisioning runs and
  the recipe steps record the event's user, the manual execute the token's subject
  (08212afe on), the internal execute the job's creator, and a retry the original
  run's user and reservation. A retry is the exception the backfill cannot see: before
  this revision an admin's retry of a health poll or of a wiring run written under the
  nil UUID kept both, so it is backfilled `health_poll` or `wiring`, the value of its
  original, not `retry`. The device check records its request body's `user_id`, and
  no product code has ever called it; a caller that sent the nil UUID there would
  read as a health poll. In the history before 08212afe the manual execute recorded
  its request body's `user_id` too, so a row written then under a caller-chosen nil
  UUID would read as a health poll or a wiring run.
- The ledger. A dynamic-instance recipe step (`_run_recipe_step`, since 8b087c36,
  #271, 2026-07-05, which also created `dynamic_instances`) runs on the hypervisor:
  its `device_id` is the hypervisor's id, an id of inventory's `hypervisors` table,
  never a device id, so no other writer can record it (a manual execute, an internal
  execute, a device check, and a retry all fetch the run's device from inventory's
  devices first, which refuses a hypervisor id, and wiring and polls run on devices).
  Every caller writes or reads its ledger row before its first step: the create
  inserts or reuses its CREATING row (`insert_or_get_creating`) before its login, and
  the teardown and the orphan destroy (`_destroy_orphaned_instance`, since 41041471,
  #896) run against a row that exists. No product code has ever deleted a row of
  `dynamic_instances`: a finished instance is kept as DESTROYED. So a recipe step
  matches its row on reservation and hypervisor, the dedupe key plays no part, and
  the teardown and orphan-destroy steps, which carry no dedupe key, are found too. A
  step matches no row only when its row was deleted by hand (the integration suite
  deletes the rows of two tests it knows created nothing) or when the create was
  redelivered after its template's hypervisor changed (the reused row keeps the first
  hypervisor, the steps run on the new one); such a step is `unknown`.
- The dedupe key. From 02554156 (#190, 2026-06-20) to 39b0fb71 (#447, 2026-07-29),
  which includes release v0.1.0, the consumer's L1, L2, and L3 provisioning and
  teardown runs (`connect_ports`, `disconnect_ports`, `create_vlan`, `add_to_vlan`,
  `remove_from_vlan`, `delete_vlan`, `configure_route`, `remove_route`, and the
  sessions' `login` and `logout`) were written with the event's dedupe key, the
  event's user (the reservation owner), and the reservation; from 8b087c36 on the
  dynamic-instance create's `login`, `create_instance`, and `logout` carry it too. No
  other writer has ever set it (a retry does not copy it). A row with a dedupe key
  that matched no ledger row and whose action is not one of the recipe's four is
  therefore one of those wiring runs. A `login` or `logout` with a dedupe key and no
  ledger match may be a wiring session's or a recipe step's whose row is gone, so it
  is `unknown`. Before 02554156 the same consumer runs had no dedupe key and are
  `unknown`.
- Every other shape is shared: a manual execute, a call made with an API token, a
  scheduled apply, a retry of any other run, a device check, and the consumer's
  provisioning runs before 02554156 all record a real user, with or without a
  reservation, and no key. The one link from a scheduled apply to its run is in
  inventory's schema, which a migration here may not read.

`retried_by` stays NULL on every existing row: no row records who retried it.

The upgrade rewrites `execution_runs` under an ACCESS EXCLUSIVE lock, held for the
whole migration (CHANGELOG, Upgrade).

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

# The only actions a dynamic-instance recipe step has ever run.
RECIPE_ACTIONS = ("login", "logout", "create_instance", "destroy_instance")


def _runs():
    return sa.table(
        "execution_runs",
        sa.column("user_id", sa.Uuid()),
        sa.column("reservation_id", sa.Uuid()),
        sa.column("device_id", sa.Uuid()),
        sa.column("action", sa.String(50)),
        sa.column("dedupe_key", sa.String(128)),
        sa.column("initiator", sa.String(32)),
        schema=_schema,
    )


def _ledger():
    return sa.table(
        "dynamic_instances",
        sa.column("reservation_id", sa.Uuid()),
        sa.column("hypervisor_id", sa.Uuid()),
        schema=_schema,
    )


def backfill_statement():
    """The one UPDATE that fills `initiator` on every existing row."""
    runs = _runs()
    ledger = _ledger()
    nil = sa.literal(NIL_USER, sa.Uuid())
    on_ledger = sa.exists().where(
        ledger.c.reservation_id == runs.c.reservation_id,
        ledger.c.hypervisor_id == runs.c.device_id,
    )
    return runs.update().values(
        initiator=sa.case(
            (
                sa.and_(runs.c.user_id == nil, runs.c.reservation_id.is_(None)),
                "health_poll",
            ),
            (
                sa.and_(runs.c.user_id == nil, runs.c.reservation_id.is_not(None)),
                "wiring",
            ),
            (on_ledger, "dynamic_instance"),
            (
                sa.and_(
                    runs.c.dedupe_key.is_not(None),
                    runs.c.action.not_in(RECIPE_ACTIONS),
                ),
                "wiring",
            ),
            else_="unknown",
        )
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
    op.execute(backfill_statement())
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
