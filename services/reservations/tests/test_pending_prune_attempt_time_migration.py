"""Migration 0020 (issue #1528): reservations.pending_fork_prune_attempted_at.

The column the pending fork-prune reconciler stamps on every row it takes and orders
by. 0020 adds it nullable with no default (every existing row reads NULL, which the
reconciler's order puts first, as never attempted) and drops it on downgrade. The
upgrade runs for real through Alembic's Operations against an in-memory SQLite table
(the shape of test_pending_fork_prune_sql_null_migration.py), its offline SQL is
checked per dialect with and without DB_SCHEMA, and the column it adds is compared with
the model's, so the two cannot drift. The Postgres run is `alembic upgrade head` in the
pg-live gate setup and test_pending_fork_prune_live_pg.py's ordering test on the
migrated table.
"""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from app.models.reservation import Reservation

_RES_DIR = Path(__file__).resolve().parent.parent
_MIGRATION_PATH = _RES_DIR / "migrations" / "versions" / "0020_pending_fork_prune_attempted_at.py"
_spec = importlib.util.spec_from_file_location("pending_fork_prune_attempted_at", _MIGRATION_PATH)
_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_migration)

_COLUMN = "pending_fork_prune_attempted_at"


@pytest.fixture
def sqlite_engine():
    """A `reservations` table of the pre-0020 shape with two rows (an undisposed
    SQLite connection is a ResourceWarning, which filterwarnings = ["error"] fails on)."""
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE reservations (id TEXT PRIMARY KEY, pending_fork_prune_device_ids JSON)"
        )
        conn.exec_driver_sql(
            "INSERT INTO reservations VALUES ('marked', '[\"a\"]'), ('unmarked', NULL)"
        )
    yield engine
    engine.dispose()


def _run(engine: sa.Engine, step) -> None:
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            step()


def _columns(engine: sa.Engine) -> dict[str, dict]:
    return {c["name"]: c for c in sa.inspect(engine).get_columns("reservations")}


def test_upgrade_adds_a_nullable_column_every_existing_row_reads_as_null(sqlite_engine):
    _run(sqlite_engine, _migration.upgrade)

    column = _columns(sqlite_engine)[_COLUMN]
    assert column["nullable"] is True
    assert column["default"] is None
    assert isinstance(column["type"], sa.DateTime)
    with sqlite_engine.connect() as conn:
        rows = conn.exec_driver_sql(f"SELECT id, {_COLUMN} FROM reservations ORDER BY id").all()
    assert rows == [("marked", None), ("unmarked", None)]


def test_downgrade_drops_the_column_and_keeps_the_rows(sqlite_engine):
    _run(sqlite_engine, _migration.upgrade)

    _run(sqlite_engine, _migration.downgrade)

    assert _COLUMN not in _columns(sqlite_engine)
    with sqlite_engine.connect() as conn:
        count = conn.exec_driver_sql("SELECT count(*) FROM reservations").scalar_one()
    assert count == 2


def _offline(dialect: str, step) -> list[str]:
    buf = io.StringIO()
    ctx = MigrationContext.configure(
        dialect_name=dialect, opts={"as_sql": True, "output_buffer": buf}
    )
    with Operations.context(ctx):
        step()
    return [" ".join(s.split()) for s in buf.getvalue().split(";") if s.strip()]


@pytest.mark.parametrize("schema", [None, "reservations"])
def test_offline_sql_on_postgres_is_one_add_and_one_drop_of_a_timestamptz(monkeypatch, schema):
    """The chain qualifies the table with DB_SCHEMA (read at import as `_schema`), as
    the stack runs it. The column is a timestamptz with no default and no index."""
    monkeypatch.setattr(_migration, "_schema", schema)
    table = f"{schema}.reservations" if schema else "reservations"

    assert _offline("postgresql", _migration.upgrade) == [
        f"ALTER TABLE {table} ADD COLUMN {_COLUMN} TIMESTAMP WITH TIME ZONE"
    ]
    assert _offline("postgresql", _migration.downgrade) == [
        f"ALTER TABLE {table} DROP COLUMN {_COLUMN}"
    ]


def test_the_migration_adds_the_column_the_model_declares():
    """Model and migration agree: a timezone-aware DateTime, nullable, no default or
    server default, not indexed, not part of any index on the table."""
    column = Reservation.__table__.c[_COLUMN]
    assert isinstance(column.type, sa.DateTime) and column.type.timezone is True
    assert column.nullable is True
    assert column.default is None and column.server_default is None
    assert column.onupdate is None
    assert not column.index
    assert all(_COLUMN not in index.columns for index in Reservation.__table__.indexes)


def test_reservations_chain_is_linear_and_0021_revises_0020():
    cfg = Config(str(_RES_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(_RES_DIR / "migrations"))
    # An unset path_separator is a DeprecationWarning, which
    # filterwarnings = ["error"] turns into a failure.
    cfg.set_main_option("path_separator", "os")
    script = ScriptDirectory.from_config(cfg)

    # One head; which revision it is belongs to the newest revision's own test
    # (0022, test_reservation_ended_at_migration.py).
    assert len(script.get_heads()) == 1
    assert script.get_revision("0021").down_revision == "0020"
    assert script.get_revision("0020").down_revision == "0019"
    on_disk = {p.stem.split("_", 1)[0] for p in (_RES_DIR / "migrations" / "versions").glob("*.py")}
    assert {r.revision for r in script.walk_revisions()} == on_disk
