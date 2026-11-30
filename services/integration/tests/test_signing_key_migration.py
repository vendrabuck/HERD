"""Migration 0003 (issue #1106): the plaintext signing key column is emptied and
dropped, every existing subscription is paused, and `signing_key_id` is added.

The upgrade and the downgrade run for real through Alembic's Operations against an
in-memory SQLite database (the shape of reservations'
`test_purpose_suggestion_unusable_reset_migration.py`), once with no schema and once
with the table in an attached database named like the deployed schema, beside a decoy
table of the same name in `main` that must be left alone, and once with the column
drop skipped so the overwrite that precedes it can be read. The Postgres run is
recorded in the PR (no integration live-Postgres suite exists).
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
    / "0003_webhook_signing_key_in_secrets.py"
)

# (id, stored key, is_active before the upgrade)
_ROWS = [
    ("00000000000000000000000000000001", "plaintext-key-one", True),
    ("00000000000000000000000000000002", "plaintext-key-two", False),
    ("00000000000000000000000000000003", "x" * 512, True),
]
_KEYS = {key for _, key, _ in _ROWS}


def _load(monkeypatch, schema: str | None):
    """The migration reads DB_SCHEMA at import, as Alembic's env does."""
    monkeypatch.setenv("DB_SCHEMA", schema or "")
    spec = importlib.util.spec_from_file_location(f"migration_0003_{schema}", _MIGRATION_PATH)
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
                    " target_url VARCHAR(2048) NOT NULL, secret VARCHAR(512) NOT NULL,"
                    " is_active BOOLEAN NOT NULL)"
                )
                for row_id, key, active in _ROWS:
                    conn.execute(
                        sa.text(
                            f"INSERT INTO {prefix}webhook_subscriptions"
                            " VALUES (:id, 'https://r.example/h', :k, :a)"
                        ),
                        {"id": row_id, "k": key, "a": active},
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
def test_upgrade_drops_the_key_column_pauses_every_row_and_adds_the_key_id(
    make_engine, monkeypatch, schema
):
    migration = _load(monkeypatch, schema)
    engine = make_engine(schema)
    prefix = f"{schema}." if schema else ""

    _run(engine, migration.upgrade)

    columns, rows = _table(engine, prefix)
    assert columns == ["id", "target_url", "is_active", "signing_key_id"]
    assert [(r[0], r[2], r[3]) for r in rows] == [(row_id, 0, None) for row_id, _, _ in _ROWS]
    assert not [cell for row in rows for cell in row if str(cell) in _KEYS]
    if schema:
        # The decoy in `main` is untouched: the upgrade wrote only the named schema.
        decoy_columns, decoy_rows = _table(engine, "main.")
        assert "secret" in decoy_columns
        assert {r[2] for r in decoy_rows} == _KEYS


class _DropColumnSkipped:
    """Alembic's `op` with `drop_column` recorded instead of run, so the values the
    upgrade left in the `secret` column can be read."""

    def __init__(self, real):
        self._real = real
        self.dropped: list[tuple[str, str]] = []

    def __getattr__(self, name):
        return getattr(self._real, name)

    def drop_column(self, table_name, column_name, **_kw):
        self.dropped.append((table_name, column_name))


@pytest.mark.parametrize("schema", [None, "integration"], ids=["no-schema", "schema"])
def test_upgrade_empties_every_stored_key_before_it_drops_the_column(
    make_engine, monkeypatch, schema
):
    """On Postgres `DROP COLUMN` only marks the column dropped: the live row
    versions keep the bytes until each row is rewritten. The upgrade's own
    overwrite is what removes the key from every live row, so it is checked with
    the drop skipped."""
    migration = _load(monkeypatch, schema)
    recorder = _DropColumnSkipped(migration.op)
    monkeypatch.setattr(migration, "op", recorder)
    engine = make_engine(schema)
    prefix = f"{schema}." if schema else ""

    _run(engine, migration.upgrade)

    assert recorder.dropped == [("webhook_subscriptions", "secret")]
    columns, rows = _table(engine, prefix)
    secret_at = columns.index("secret")
    assert [r[secret_at] for r in rows] == ["", "", ""]


@pytest.mark.parametrize("schema", [None, "integration"], ids=["no-schema", "schema"])
def test_downgrade_restores_a_fresh_random_key_per_row_and_keeps_rows_paused(
    make_engine, monkeypatch, schema
):
    migration = _load(monkeypatch, schema)
    engine = make_engine(schema)
    prefix = f"{schema}." if schema else ""
    _run(engine, migration.upgrade)
    with engine.begin() as conn:
        conn.execute(sa.text(f"UPDATE {prefix}webhook_subscriptions SET is_active = 1"))

    _run(engine, migration.downgrade)

    columns, rows = _table(engine, prefix)
    assert columns == ["id", "target_url", "is_active", "secret"]
    restored = [r[3] for r in rows]
    assert all(isinstance(k, str) and len(k) >= 32 for k in restored)
    assert len(set(restored)) == len(restored)
    assert not set(restored) & _KEYS
    assert [r[2] for r in rows] == [0, 0, 0]
