"""Migration 0031 adds the columns the model has, and its downgrade drops them (issue
#2584, RES-PROGRESS-1, RES-PROGRESS-5). No row is filled in."""

import io
from pathlib import Path

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from app.models.reservation import Reservation

_RES_DIR = Path(__file__).resolve().parents[1]
ADDED = {
    "provision_progress_at": "TIMESTAMP WITH TIME ZONE",
    "provision_signed_at": "TIMESTAMP WITH TIME ZONE",
    "provision_stage": "VARCHAR(20)",
    "provision_made": "INTEGER DEFAULT '0' NOT NULL",
    "provision_failure": "VARCHAR(40)",
}


def _offline(step) -> list[str]:
    buf = io.StringIO()
    ctx = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buf}
    )
    with Operations.context(ctx):
        step()
    return [" ".join(line.split()) for line in buf.getvalue().split(";") if line.strip()]


def test_the_migration_adds_the_columns_and_the_downgrade_drops_them():
    cfg = Config(str(_RES_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(_RES_DIR / "migrations"))
    cfg.set_main_option("path_separator", "os")
    migration = ScriptDirectory.from_config(cfg).get_revision("0031").module
    table = "reservations" if not migration._schema else f"{migration._schema}.reservations"
    assert _offline(migration.upgrade) == [
        f"ALTER TABLE {table} ADD COLUMN {name} {kind}" for name, kind in ADDED.items()
    ]
    assert _offline(migration.downgrade) == [
        f"ALTER TABLE {table} DROP COLUMN {name}" for name in reversed(ADDED)
    ]


def test_the_model_has_the_columns_as_the_migration_adds_them():
    for name, kind in ADDED.items():
        column = Reservation.__table__.c[name]
        assert column.nullable is ("NOT NULL" not in kind)
        assert (column.server_default is not None) is ("DEFAULT" in kind)
        assert getattr(column.type, "length", None) == {
            "provision_stage": 20,
            "provision_failure": 40,
        }.get(name)
