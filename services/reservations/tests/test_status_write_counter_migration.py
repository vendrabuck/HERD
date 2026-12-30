"""Migration 0029 (RES-HOLD-14): the table status_write_counter.

0029 adds an empty table and touches no other; downgrade drops it. The first number drawn
makes the row. The steps run for real through Alembic's Operations on in-memory SQLite, and
their offline SQL is checked for Postgres with and without DB_SCHEMA. The Postgres run is
`alembic upgrade head` in the pg-live gate setup and the migration parity suite, which holds
it to the model.
"""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_PATH = Path(__file__).resolve().parents[1] / "migrations/versions/0029_status_write_counter.py"
_spec = importlib.util.spec_from_file_location("status_write_counter", _PATH)
_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_migration)


def test_upgrade_adds_an_empty_table_and_downgrade_drops_it():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql("CREATE TABLE reservations (id INTEGER PRIMARY KEY)")
        _migration.upgrade()
        assert conn.exec_driver_sql("SELECT count(*) FROM status_write_counter").scalar() == 0
        conn.exec_driver_sql("INSERT INTO status_write_counter (id, last_number) VALUES (1, 7)")
        _migration.downgrade()
        assert sa.inspect(conn).get_table_names() == ["reservations"]
    engine.dispose()


@pytest.mark.parametrize("schema", [None, "reservations"])
def test_offline_sql_on_postgres_is_one_create_and_one_drop(monkeypatch, schema):
    monkeypatch.setattr(_migration, "_schema", schema)
    table = f"{schema}.status_write_counter" if schema else "status_write_counter"

    def offline(step) -> str:
        buf = io.StringIO()
        ctx = MigrationContext.configure(
            dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buf}
        )
        with Operations.context(ctx):
            step()
        return " ".join(buf.getvalue().split())

    assert offline(_migration.upgrade) == (
        f"CREATE TABLE {table} ( id INTEGER NOT NULL, last_number BIGINT NOT NULL, "
        "PRIMARY KEY (id) );"
    )
    assert offline(_migration.downgrade) == f"DROP TABLE {table};"
