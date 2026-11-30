"""Converge an upgraded inventory schema on the one its models build (issue #1348).

A fresh stack builds this schema with `create_all` from the models and stamps the
chain's head; a stack upgraded in place built it with this chain. The migration
parity suite (`services/common/tests/test_migration_model_parity_live_pg.py`)
compared the two and found them apart in the ways this revision removes. The
models are the target: they are what every fresh install, CI, and the gates run.

- Constraint names: a constraint the chain named itself is renamed to the
  model's name (Postgres's default `<table>_<column>_key`, or the model's own).
- NOT NULL: a column the model declares NOT NULL is made so. A NULL there can
  only come from an explicit NULL write; it is first set to the time of this
  migration (every one of these columns is a timestamp that defaults to now()).
- Server defaults: a default only the chain set is dropped. Fresh installs, every
  test stack among them, have never had one.
- `devices.template_id`: migration 0003 added it nullable and filled no row, so a
  device older than 0003 may still hold NULL, and there is no template to give it
  here. The column is made NOT NULL only when no such device remains; otherwise
  it is left nullable and a warning on the migration's log (alembic's
  `alembic.runtime.migration` logger) gives the count of devices to fix by hand
  and the statement to run after.
- `devicetype`, the enum of the `device_type` column migration 0003 dropped, is
  dropped: no column uses it (DROP TYPE without CASCADE fails if one did).

Every step is written to be a no-op on a schema the models built (the suite
replays this revision on one and requires no change), so an install that mixes
the two shapes, a fresh stack that later ran newer migrations, converges object
by object.

On existing data: renames, dropped defaults, and the dropped type change only the
catalog and touch no row. Each NOT NULL step updates only the NULL rows (none on an
install whose rows were all written by the app) and then runs one ALTER TABLE, whose
NOT NULL check scans the table once. On devices, after a count of the devices
without a template, `template_id` joins the timestamps in that one ALTER TABLE when
the count is 0. Every lock taken here, at most ACCESS EXCLUSIVE (which blocks the
table's reads and writes), is held for the rest of this service's upgrade
transaction: `alembic upgrade head` runs every pending revision in one transaction
and commits at the end.

Revision ID: 0025
Revises: 0024
Create Date: 2026-11-30 00:00:00.000000
"""

import logging
import os

import sqlalchemy as sa
from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None
logger = logging.getLogger("alembic.runtime.migration")


def _q(name: str) -> str:
    return f"{_schema}.{name}" if _schema else name


def _rename_constraint(table: str, old: str, new: str) -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = '{_q(table)}'::regclass AND conname = '{old}'
            ) THEN
                ALTER TABLE {_q(table)} RENAME CONSTRAINT {old} TO {new};
            END IF;
        END
        $$
        """
    )


def _backfill(table: str, fills: dict[str, str]) -> None:
    """Fill each column's NULLs with the value the app already reads them as."""
    for column, fill in fills.items():
        op.execute(f"UPDATE {_q(table)} SET {column} = {fill} WHERE {column} IS NULL")


def _forbid_null(table: str, columns: list[str]) -> None:
    """One ALTER TABLE, so its NOT NULL check scans the table once."""
    clauses = ", ".join(f"ALTER COLUMN {column} SET NOT NULL" for column in columns)
    op.execute(f"ALTER TABLE {_q(table)} {clauses}")


def _set_not_null(table: str, fills: dict[str, str]) -> None:
    _backfill(table, fills)
    _forbid_null(table, list(fills))


def _drop_not_null(table: str, columns: list[str]) -> None:
    clauses = ", ".join(f"ALTER COLUMN {column} DROP NOT NULL" for column in columns)
    op.execute(f"ALTER TABLE {_q(table)} {clauses}")


def _drop_default(table: str, column: str) -> None:
    op.execute(f"ALTER TABLE {_q(table)} ALTER COLUMN {column} DROP DEFAULT")


def _set_default(table: str, column: str, default: str) -> None:
    op.execute(f"ALTER TABLE {_q(table)} ALTER COLUMN {column} SET DEFAULT {default}")


def upgrade() -> None:
    _rename_constraint("devices", "uq_devices_name", "devices_name_key")
    _rename_constraint("devices", "uq_devices_request_id", "devices_request_id_key")
    _rename_constraint(
        "devices", "devices_current_config_version_id_fkey", "fk_device_current_config_version"
    )
    _drop_default("device_config_apply_jobs", "author_name")
    _drop_default("device_config_apply_jobs", "dry_run")
    _drop_default("device_config_apply_jobs", "status")
    _drop_default("device_config_versions", "author_name")
    _drop_default("devices", "field_data")
    _drop_default("devices", "status")
    _drop_default("driver_packages", "supports_dry_run")
    _drop_default("driver_packages", "supports_vrf")
    _drop_default("ports", "field_data")
    _set_not_null("device_group_devices", {"added_at": "now()"})
    _set_not_null("device_group_permissions", {"assigned_at": "now()"})
    _set_not_null("device_groups", {"created_at": "now()"})
    _set_not_null("device_templates", {"created_at": "now()", "updated_at": "now()"})
    # devices: template_id joins the timestamps' ALTER TABLE when no device lacks a
    # template, so the table's NOT NULL check scans it once either way.
    _backfill("devices", {"created_at": "now()", "updated_at": "now()"})
    devices = _q("devices")
    missing = (
        op.get_bind()
        .execute(sa.text(f"SELECT count(*) FROM {devices} WHERE template_id IS NULL"))
        .scalar_one()
    )
    if missing == 0:
        _forbid_null("devices", ["created_at", "updated_at", "template_id"])
    else:
        _forbid_null("devices", ["created_at", "updated_at"])
        logger.warning(
            "devices.template_id left nullable: %d device(s) have no template. Give each "
            "one a template, then run: ALTER TABLE %s ALTER COLUMN template_id SET NOT NULL",
            missing,
            devices,
        )
    _set_not_null("driver_packages", {"created_at": "now()", "updated_at": "now()"})
    _set_not_null("hypervisors", {"created_at": "now()", "updated_at": "now()"})
    _set_not_null("ports", {"created_at": "now()", "updated_at": "now()"})
    op.execute(f"DROP TYPE IF EXISTS {_q('devicetype')}")


def downgrade() -> None:
    op.execute(
        f"CREATE TYPE {_q('devicetype')} AS ENUM "
        "('FIREWALL', 'SWITCH', 'ROUTER', 'TRAFFIC_SHAPER', 'OTHER')"
    )
    op.execute(f"ALTER TABLE {_q('devices')} ALTER COLUMN template_id DROP NOT NULL")
    _drop_not_null("ports", ["created_at", "updated_at"])
    _drop_not_null("hypervisors", ["created_at", "updated_at"])
    _drop_not_null("driver_packages", ["created_at", "updated_at"])
    _drop_not_null("devices", ["created_at", "updated_at"])
    _drop_not_null("device_templates", ["created_at", "updated_at"])
    _drop_not_null("device_groups", ["created_at"])
    _drop_not_null("device_group_permissions", ["assigned_at"])
    _drop_not_null("device_group_devices", ["added_at"])
    _set_default("ports", "field_data", "'{}'")
    _set_default("driver_packages", "supports_vrf", "false")
    _set_default("driver_packages", "supports_dry_run", "false")
    _set_default("devices", "status", "'AVAILABLE'")
    _set_default("devices", "field_data", "'{}'")
    _set_default("device_config_versions", "author_name", "''")
    _set_default("device_config_apply_jobs", "status", "'pending'")
    _set_default("device_config_apply_jobs", "dry_run", "false")
    _set_default("device_config_apply_jobs", "author_name", "''")
    _rename_constraint(
        "devices", "fk_device_current_config_version", "devices_current_config_version_id_fkey"
    )
    _rename_constraint("devices", "devices_request_id_key", "uq_devices_request_id")
    _rename_constraint("devices", "devices_name_key", "uq_devices_name")
