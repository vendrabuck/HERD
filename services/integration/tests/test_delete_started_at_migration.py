"""Migration 0005 (issue #1771): `delete_started_at` is added, null on every row, and
the downgrade pauses each row whose delete had begun before it drops the column.

The upgrade and the downgrade run for real through Alembic's Operations against an
in-memory SQLite database, in the shape of `test_signing_key_migration.py`: once with
no schema and once with the table in an attached database named like the deployed
schema, beside a decoy table of the same name in `main` that must be left alone. The
Postgres run is the migration parity suite
(`services/common/tests/test_migration_model_parity_live_pg.py`).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_MIGRATION_PATH = (
    Path(__file__).resolve().parent.parent
    / "migrations"
    / "versions"
    / "0005_webhook_delete_started_at.py"
)

# (id, is_active)
_ROWS = [
    ("00000000000000000000000000000001", True),
    ("00000000000000000000000000000002", False),
    ("00000000000000000000000000000003", True),
]


def _load(monkeypatch, schema: str | None):
    """The migration reads DB_SCHEMA at import, as Alembic's env does."""
    monkeypatch.setenv("DB_SCHEMA", schema or "")
    spec = importlib.util.spec_from_file_location(f"migration_0005_{schema}", _MIGRATION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def make_engine():
    engines: list[sa.Engine] = []

    def _make(schema: str | None) -> sa.Engine:
        engine = sa.create_engine("sqlite://")
        engines.append(engine)
        prefixes = ["main.", f"{schema}."] if schema else [""]
        with engine.begin() as conn:
            if schema:
                conn.exec_driver_sql(f"ATTACH DATABASE ':memory:' AS {schema}")
            for prefix in prefixes:
                conn.exec_driver_sql(
                    f"CREATE TABLE {prefix}webhook_subscriptions (id CHAR(32) PRIMARY KEY,"
                    " target_url VARCHAR(2048) NOT NULL, is_active BOOLEAN NOT NULL,"
                    " signing_key_id CHAR(32))"
                )
                for row_id, active in _ROWS:
                    conn.execute(
                        sa.text(
                            f"INSERT INTO {prefix}webhook_subscriptions"
                            " VALUES (:id, 'https://r.example/h', :a, NULL)"
                        ),
                        {"id": row_id, "a": active},
                    )
        return engine

    yield _make
    for engine in engines:
        engine.dispose()


def _run(engine: sa.Engine, step) -> None:
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            step()


def _table(engine: sa.Engine, prefix: str) -> tuple[list[str], list[tuple]]:
    with engine.connect() as conn:
        result = conn.execute(sa.text(f"SELECT * FROM {prefix}webhook_subscriptions ORDER BY id"))
        return list(result.keys()), [tuple(row) for row in result]


@pytest.mark.parametrize("schema", [None, "integration"], ids=["no-schema", "schema"])
def test_upgrade_adds_delete_started_at_null_on_every_row_and_changes_no_row(
    make_engine, monkeypatch, schema
):
    migration = _load(monkeypatch, schema)
    engine = make_engine(schema)
    prefix = f"{schema}." if schema else ""

    _run(engine, migration.upgrade)

    columns, rows = _table(engine, prefix)
    assert columns == ["id", "target_url", "is_active", "signing_key_id", "delete_started_at"]
    assert [(r[0], bool(r[2]), r[4]) for r in rows] == [(i, a, None) for i, a in _ROWS]
    if schema:
        decoy_columns, _ = _table(engine, "main.")
        assert "delete_started_at" not in decoy_columns


@pytest.mark.parametrize("schema", [None, "integration"], ids=["no-schema", "schema"])
def test_downgrade_pauses_exactly_the_rows_whose_delete_began_and_drops_the_column(
    make_engine, monkeypatch, schema
):
    """The release before the column does not read it, so a row whose delete began
    (its key may be gone) is paused rather than handed back as a live subscription.
    Every other row keeps its `is_active`."""
    migration = _load(monkeypatch, schema)
    engine = make_engine(schema)
    prefix = f"{schema}." if schema else ""
    _run(engine, migration.upgrade)
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                f"UPDATE {prefix}webhook_subscriptions SET delete_started_at = "
                "'2026-12-06 00:00:00' WHERE id = :id"
            ),
            {"id": _ROWS[0][0]},
        )

    _run(engine, migration.downgrade)

    columns, rows = _table(engine, prefix)
    assert columns == ["id", "target_url", "is_active", "signing_key_id"]
    assert [(r[0], bool(r[2])) for r in rows] == [
        (_ROWS[0][0], False),
        (_ROWS[1][0], False),
        (_ROWS[2][0], True),
    ]
    if schema:
        _, decoy_rows = _table(engine, "main.")
        assert [bool(r[2]) for r in decoy_rows] == [a for _, a in _ROWS]
