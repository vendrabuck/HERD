"""Migration 0028 (RES-HOLD-12): the table owed_releases.

0028 adds an empty table and touches no other; downgrade drops it. The steps run for real
through Alembic's Operations on in-memory SQLite, and their offline SQL is checked for
Postgres with and without DB_SCHEMA. The Postgres run is `alembic upgrade head` in the
pg-live gate setup and the migration parity suite, which holds it to the model.
"""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_PATH = Path(__file__).resolve().parents[1] / "migrations/versions/0028_owed_releases.py"
_spec = importlib.util.spec_from_file_location("owed_releases", _PATH)
_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_migration)


@pytest.fixture
def engine():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE reservations (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("INSERT INTO reservations (id) VALUES (1)")
    yield engine
    engine.dispose()


def _run(engine: sa.Engine, step) -> None:
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        step()


def test_upgrade_adds_an_empty_table_and_downgrade_drops_it(engine):
    _run(engine, _migration.upgrade)
    with engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM owed_releases").scalar() == 0
        conn.exec_driver_sql(
            "INSERT INTO owed_releases (reservation_id, device_id, owed_at) VALUES ('r', 'd', 't')"
        )
        row = conn.exec_driver_sql("SELECT tried_at, refusals FROM owed_releases").one()
    assert tuple(row) == (None, 0)
    with engine.begin() as conn, pytest.raises(sa.exc.IntegrityError):
        conn.exec_driver_sql(
            "INSERT INTO owed_releases (reservation_id, device_id, owed_at) VALUES ('r', 'd', 'u')"
        )
    _run(engine, _migration.downgrade)
    assert sa.inspect(engine).get_table_names() == ["reservations"]
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT id FROM reservations").scalars().all() == [1]


@pytest.mark.parametrize("schema", [None, "reservations"])
def test_offline_sql_on_postgres_is_one_create_and_one_drop(monkeypatch, schema):
    monkeypatch.setattr(_migration, "_schema", schema)
    table = f"{schema}.owed_releases" if schema else "owed_releases"

    def offline(step) -> str:
        buf = io.StringIO()
        ctx = MigrationContext.configure(
            dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buf}
        )
        with Operations.context(ctx):
            step()
        return " ".join(buf.getvalue().split())

    assert offline(_migration.upgrade) == (
        f"CREATE TABLE {table} ( reservation_id UUID NOT NULL, device_id UUID NOT NULL, "
        "owed_at TIMESTAMP WITH TIME ZONE NOT NULL, tried_at TIMESTAMP WITH TIME ZONE, "
        "refusals INTEGER DEFAULT '0' NOT NULL, PRIMARY KEY (reservation_id, device_id) );"
    )
    assert offline(_migration.downgrade) == f"DROP TABLE {table};"
