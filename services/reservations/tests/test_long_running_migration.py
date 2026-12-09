"""Migration 0022 (issue #1943): reservations.long_running_declared_at and
reservations.long_running_note.

0022 adds both columns nullable with no default (every existing row reads NULL in
both, which is "not declared") and drops both on downgrade. The upgrade runs for real
through Alembic's Operations against an in-memory SQLite table holding a row of every
status, declared or not (the shape of test_pending_prune_attempt_time_migration.py);
its offline SQL is checked for Postgres with and without DB_SCHEMA; and the columns
it adds are compared with the model's, so the two cannot drift. The Postgres run is
`alembic upgrade head` in the pg-live gate setup and the migration parity suite.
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
from app.models.reservation import LONG_RUNNING_NOTE_MAX_LENGTH, Reservation, ReservationStatus

_RES_DIR = Path(__file__).resolve().parent.parent
_MIGRATION_PATH = _RES_DIR / "migrations" / "versions" / "0022_long_running_declaration.py"
_spec = importlib.util.spec_from_file_location("long_running_declaration", _MIGRATION_PATH)
_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_migration)

_DECLARED = "long_running_declared_at"
_NOTE = "long_running_note"
_ROWS = [(f"row-{s.value}", s.value, f"purpose {s.value}") for s in ReservationStatus]


@pytest.fixture
def sqlite_engine():
    """A `reservations` table of the pre-0022 shape with one row per status (an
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


def test_upgrade_adds_two_nullable_columns_every_existing_row_reads_as_not_declared(
    sqlite_engine,
):
    _run(sqlite_engine, _migration.upgrade)

    columns = _columns(sqlite_engine)
    assert columns[_DECLARED]["nullable"] is True
    assert columns[_DECLARED]["default"] is None
    assert isinstance(columns[_DECLARED]["type"], sa.DateTime)
    assert columns[_NOTE]["nullable"] is True
    assert columns[_NOTE]["default"] is None
    assert isinstance(columns[_NOTE]["type"], sa.String)
    assert columns[_NOTE]["type"].length == LONG_RUNNING_NOTE_MAX_LENGTH
    assert _rows(sqlite_engine, f"id, status, purpose, {_DECLARED}, {_NOTE}") == sorted(
        row + (None, None) for row in _ROWS
    )


def test_downgrade_drops_both_columns_and_keeps_the_rows_then_upgrades_again(sqlite_engine):
    _run(sqlite_engine, _migration.upgrade)
    with sqlite_engine.begin() as conn:
        conn.exec_driver_sql(
            f"UPDATE reservations SET {_DECLARED} = '2026-01-01 00:00:00', {_NOTE} = 'soak' "
            "WHERE status = 'ACTIVE'"
        )

    _run(sqlite_engine, _migration.downgrade)

    assert {_DECLARED, _NOTE}.isdisjoint(_columns(sqlite_engine))
    assert _rows(sqlite_engine, "id, status, purpose") == sorted(_ROWS)

    _run(sqlite_engine, _migration.upgrade)
    assert _rows(sqlite_engine, f"{_DECLARED}, {_NOTE}") == [(None, None)] * len(_ROWS)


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
        f"ALTER TABLE {table} ADD COLUMN {_DECLARED} TIMESTAMP WITH TIME ZONE",
        f"ALTER TABLE {table} ADD COLUMN {_NOTE} VARCHAR(200)",
    ]
    assert _offline("postgresql", _migration.downgrade) == [
        f"ALTER TABLE {table} DROP COLUMN {_NOTE}",
        f"ALTER TABLE {table} DROP COLUMN {_DECLARED}",
    ]


def test_the_migration_adds_the_columns_the_model_declares():
    """Model and migration agree: a timezone-aware DateTime and a String(200), both
    nullable, with no default, server default, or onupdate, and not indexed."""
    declared = Reservation.__table__.c[_DECLARED]
    note = Reservation.__table__.c[_NOTE]
    assert isinstance(declared.type, sa.DateTime) and declared.type.timezone is True
    assert isinstance(note.type, sa.String) and note.type.length == 200
    for column in (declared, note):
        assert column.nullable is True
        assert column.default is None and column.server_default is None
        assert column.onupdate is None
        assert not column.index
        assert all(column.name not in index.columns for index in Reservation.__table__.indexes)


def test_reservations_chain_is_linear_and_0022_revises_0021():
    cfg = Config(str(_RES_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(_RES_DIR / "migrations"))
    # An unset path_separator is a DeprecationWarning, which
    # filterwarnings = ["error"] turns into a failure.
    cfg.set_main_option("path_separator", "os")
    script = ScriptDirectory.from_config(cfg)

    # One head; which revision it is belongs to the newest revision's own test
    # (0023, test_reservation_ended_at_migration.py).
    assert len(script.get_heads()) == 1
    assert script.get_revision("0022").down_revision == "0021"
    on_disk = {p.stem.split("_", 1)[0] for p in (_RES_DIR / "migrations" / "versions").glob("*.py")}
    assert {r.revision for r in script.walk_revisions()} == on_disk
