"""Migration 0030 (RES-TOPO-9, issue #2553): reservations.booked_topology_version_id.

0030 adds one nullable column with no default and touches no row; downgrade drops it. The
steps run for real through Alembic's Operations on in-memory SQLite, and their offline SQL is
checked for Postgres with and without DB_SCHEMA. The Postgres run is `alembic upgrade head`
in the pg-live gate setup and the migration parity suite, which holds it to the model.
"""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_PATH = Path(__file__).resolve().parents[1] / "migrations/versions/0030_booked_topology_version.py"
_spec = importlib.util.spec_from_file_location("booked_topology_version", _PATH)
_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_migration)


def test_the_column_is_added_and_dropped_and_no_row_is_touched():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql("CREATE TABLE reservations (id INTEGER PRIMARY KEY, topology_id TEXT)")
        conn.exec_driver_sql("INSERT INTO reservations VALUES (1, 't'), (2, NULL)")
        _migration.upgrade()
        rows = conn.exec_driver_sql("SELECT * FROM reservations ORDER BY id").all()
        assert rows == [(1, "t", None), (2, None, None)]
        _migration.downgrade()
        columns = [c["name"] for c in sa.inspect(conn).get_columns("reservations")]
        assert columns == ["id", "topology_id"]
        rows = conn.exec_driver_sql("SELECT * FROM reservations ORDER BY id").all()
        assert rows == [(1, "t"), (2, None)]
    engine.dispose()


@pytest.mark.parametrize("schema", [None, "reservations"])
def test_offline_sql_on_postgres_is_one_add_and_one_drop(monkeypatch, schema):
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
        f"ALTER TABLE {table} ADD COLUMN booked_topology_version_id UUID;"
    )
    assert offline(_migration.downgrade) == (
        f"ALTER TABLE {table} DROP COLUMN booked_topology_version_id;"
    )
