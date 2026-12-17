"""Migration 0025 (RES-FORK-21): reservations.wiring_refusal and
reservations.wiring_refused_at.

0025 adds both columns nullable with no default (every existing row reads NULL in
both, "no refusal") and drops both on downgrade. The upgrade runs for real through
Alembic's Operations against an in-memory SQLite table holding a row of every status
(the shape of test_long_running_migration.py); its offline SQL is checked for Postgres
with and without DB_SCHEMA; and the columns it adds are compared with the model's, so
the two cannot drift. The Postgres run is `alembic upgrade head` in the pg-live gate
setup and the migration parity suite.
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
from app.models.reservation import Reservation, ReservationStatus

_RES_DIR = Path(__file__).resolve().parent.parent
_MIGRATION_PATH = _RES_DIR / "migrations" / "versions" / "0025_wiring_refusal.py"
_spec = importlib.util.spec_from_file_location("wiring_refusal", _MIGRATION_PATH)
_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_migration)

_RECORD = "wiring_refusal"
_AT = "wiring_refused_at"
_ROWS = [(f"row-{s.value}", s.value, f"purpose {s.value}") for s in ReservationStatus]


@pytest.fixture
def sqlite_engine():
    """A `reservations` table of the pre-0025 shape with one row per status (an
    undisposed SQLite connection is a ResourceWarning, which filterwarnings =
    ["error"] fails on)."""
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE reservations (id TEXT PRIMARY KEY, status TEXT, purpose TEXT)"
        )
        for row in _ROWS:
            conn.exec_driver_sql("INSERT INTO reservations VALUES (?, ?, ?)", row)
    yield engine
    engine.dispose()


def _run(engine: sa.Engine, step) -> None:
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            step()


def _columns(engine: sa.Engine) -> dict[str, dict]:
    return {c["name"]: c for c in sa.inspect(engine).get_columns("reservations")}


def _rows(engine: sa.Engine, columns: str) -> list[tuple]:
    with engine.connect() as conn:
        return conn.exec_driver_sql(f"SELECT {columns} FROM reservations ORDER BY id").all()


def test_upgrade_adds_two_nullable_columns_every_existing_row_reads_as_sql_null(sqlite_engine):
    _run(sqlite_engine, _migration.upgrade)

    columns = _columns(sqlite_engine)
    assert columns[_RECORD]["nullable"] is True
    assert columns[_RECORD]["default"] is None
    assert isinstance(columns[_RECORD]["type"], sa.JSON)
    assert columns[_AT]["nullable"] is True
    assert columns[_AT]["default"] is None
    assert isinstance(columns[_AT]["type"], sa.DateTime)
    assert _rows(sqlite_engine, f"id, status, purpose, {_RECORD} IS NULL, {_AT} IS NULL") == sorted(
        row + (1, 1) for row in _ROWS
    )


def test_downgrade_drops_both_columns_and_keeps_the_rows_then_upgrades_again(sqlite_engine):
    _run(sqlite_engine, _migration.upgrade)
    with sqlite_engine.begin() as conn:
        conn.exec_driver_sql(
            f'UPDATE reservations SET {_RECORD} = \'{{"reason": "other"}}\', '
            f"{_AT} = '2026-01-01 00:00:00' WHERE status = 'ACTIVE'"
        )

    _run(sqlite_engine, _migration.downgrade)

    assert {_RECORD, _AT}.isdisjoint(_columns(sqlite_engine))
    assert _rows(sqlite_engine, "id, status, purpose") == sorted(_ROWS)

    _run(sqlite_engine, _migration.upgrade)
    assert _rows(sqlite_engine, f"{_RECORD}, {_AT}") == [(None, None)] * len(_ROWS)


def _offline(dialect: str, step) -> list[str]:
    buf = io.StringIO()
    ctx = MigrationContext.configure(
        dialect_name=dialect, opts={"as_sql": True, "output_buffer": buf}
    )
    with Operations.context(ctx):
        step()
    return [" ".join(s.split()) for s in buf.getvalue().split(";") if s.strip()]


@pytest.mark.parametrize("schema", [None, "reservations"])
def test_offline_sql_on_postgres_is_two_adds_and_two_drops(monkeypatch, schema):
    """The chain qualifies the table with DB_SCHEMA (read at import as `_schema`), as
    the stack runs it. No default, no index, no backfill: no row is rewritten."""
    monkeypatch.setattr(_migration, "_schema", schema)
    table = f"{schema}.reservations" if schema else "reservations"

    assert _offline("postgresql", _migration.upgrade) == [
        f"ALTER TABLE {table} ADD COLUMN {_RECORD} JSON",
        f"ALTER TABLE {table} ADD COLUMN {_AT} TIMESTAMP WITH TIME ZONE",
    ]
    assert _offline("postgresql", _migration.downgrade) == [
        f"ALTER TABLE {table} DROP COLUMN {_AT}",
        f"ALTER TABLE {table} DROP COLUMN {_RECORD}",
    ]


def test_the_migration_adds_the_columns_the_model_declares():
    """Model and migration agree: a JSON that stores a Python None as SQL NULL and a
    timezone-aware DateTime, both nullable, with no default, server default, or
    onupdate, and not indexed."""
    record = Reservation.__table__.c[_RECORD]
    at = Reservation.__table__.c[_AT]
    assert isinstance(record.type, sa.JSON) and record.type.none_as_null is True
    assert isinstance(at.type, sa.DateTime) and at.type.timezone is True
    for column in (record, at):
        assert column.nullable is True
        assert column.default is None and column.server_default is None
        assert column.onupdate is None
        assert not column.index
        assert all(column.name not in index.columns for index in Reservation.__table__.indexes)


def test_reservations_chain_is_linear_and_0025_revises_0024():
    cfg = Config(str(_RES_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(_RES_DIR / "migrations"))
    # An unset path_separator is a DeprecationWarning, which
    # filterwarnings = ["error"] turns into a failure.
    cfg.set_main_option("path_separator", "os")
    script = ScriptDirectory.from_config(cfg)

    assert script.get_heads() == ["0025"]
    assert script.get_revision("0025").down_revision == "0024"
    on_disk = {p.stem.split("_", 1)[0] for p in (_RES_DIR / "migrations" / "versions").glob("*.py")}
    assert {r.revision for r in script.walk_revisions()} == on_disk
