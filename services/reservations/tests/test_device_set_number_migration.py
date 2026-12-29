"""Migration 0027 (RES-FORK-28): reservations.device_set_number.

0027 adds the column NOT NULL with the constant default 0, so every existing row, and every
row the release before inserts beside it, reads 0; downgrade drops it. The steps run for
real through Alembic's Operations on in-memory SQLite, and their offline SQL is checked for
Postgres with and without DB_SCHEMA. The Postgres run is `alembic upgrade head` in the
pg-live gate setup and the migration parity suite.
"""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_PATH = Path(__file__).resolve().parents[1] / "migrations/versions/0027_device_set_number.py"
_spec = importlib.util.spec_from_file_location("device_set_number", _PATH)
_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_migration)


@pytest.fixture
def engine():
    """A database of the pre-0027 shape, cut to one column, with one row."""
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE reservations (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("INSERT INTO reservations (id) VALUES (1)")
    yield engine
    engine.dispose()


def _run(engine: sa.Engine, step) -> None:
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        step()


def _rows(engine: sa.Engine) -> list[tuple]:
    with engine.connect() as conn:
        return [tuple(r) for r in conn.exec_driver_sql("SELECT * FROM reservations ORDER BY id")]


def test_every_row_there_is_and_every_row_of_the_release_before_reads_0(engine):
    _run(engine, _migration.upgrade)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO reservations (id) VALUES (2)")
    assert _rows(engine) == [(1, 0), (2, 0)]
    [column] = [c for c in sa.inspect(engine).get_columns("reservations") if c["name"] != "id"]
    assert (column["name"], column["nullable"]) == ("device_set_number", False)


def test_downgrade_drops_the_column_and_an_upgrade_after_it_starts_at_0(engine):
    _run(engine, _migration.upgrade)
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE reservations SET device_set_number = 7")
    _run(engine, _migration.downgrade)
    assert _rows(engine) == [(1,)]
    _run(engine, _migration.upgrade)
    assert _rows(engine) == [(1, 0)]


@pytest.mark.parametrize("schema", [None, "reservations"])
def test_offline_sql_on_postgres_is_one_add_and_one_drop(monkeypatch, schema):
    """A constant default and no backfill: no row is rewritten."""
    monkeypatch.setattr(_migration, "_schema", schema)
    table = f"{schema}.reservations" if schema else "reservations"

    def offline(step) -> str:
        buf = io.StringIO()
        ctx = MigrationContext.configure(
            dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buf}
        )
        with Operations.context(ctx):
            step()
        return " ".join(buf.getvalue().split())

    assert offline(_migration.upgrade) == (
        f"ALTER TABLE {table} ADD COLUMN device_set_number INTEGER DEFAULT '0' NOT NULL;"
    )
    assert offline(_migration.downgrade) == f"ALTER TABLE {table} DROP COLUMN device_set_number;"
