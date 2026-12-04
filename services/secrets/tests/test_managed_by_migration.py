"""Migration 0003 (issue #1650): `managed_by` is added and every existing webhook
signing key is marked as managed by the integration service, by name prefix.

The upgrade and the downgrade run for real through Alembic's Operations against an
in-memory SQLite database (the shape of integration's
`test_signing_key_migration.py`), once with no schema and once with the table in an
attached database named like the deployed schema, beside a decoy table of the same
name in `main` that must be left alone. The rows enumerate the ways a name can be
near the prefix without starting with it: the prefix further in, a changed case, an
underscore or a missing character where a `LIKE` pattern would match a wildcard, and
the prefix without its last character. Only the names that start with the exact
prefix are marked. The Postgres run of the same file is the migration parity suite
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
    Path(__file__).resolve().parent.parent / "migrations" / "versions" / "0003_secret_managed_by.py"
)

# (name, marked by the upgrade)
_ROWS = [
    ("webhook-signing-key-00000000-0000-4000-8000-000000000001", True),
    ("webhook-signing-key-", True),
    ("webhook-signing-key-x", True),
    # Decoys: each only resembles the prefix.
    ("lab-webhook-signing-key-00000000-0000-4000-8000-000000000002", False),
    ("x webhook-signing-key-", False),
    ("Webhook-signing-key-00000000-0000-4000-8000-000000000003", False),
    ("WEBHOOK-SIGNING-KEY-00000000-0000-4000-8000-000000000004", False),
    ("webhook_signing_key_00000000-0000-4000-8000-000000000005", False),
    ("webhookXsigningXkeyX00000000-0000-4000-8000-000000000006", False),
    ("webhook-signing-key", False),
    ("webhook-signing-keyX", False),
    ("pve-root", False),
    ("%webhook-signing-key-", False),
]


def _load(monkeypatch, schema: str | None):
    """The migration reads DB_SCHEMA at import, as Alembic's env does."""
    monkeypatch.setenv("DB_SCHEMA", schema or "")
    spec = importlib.util.spec_from_file_location(
        f"secrets_migration_0003_{schema}", _MIGRATION_PATH
    )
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
                    f"CREATE TABLE {prefix}secrets (id INTEGER PRIMARY KEY,"
                    " name VARCHAR(255) NOT NULL UNIQUE, type VARCHAR(32) NOT NULL)"
                )
                for row_id, (name, _) in enumerate(_ROWS):
                    conn.execute(
                        sa.text(f"INSERT INTO {prefix}secrets VALUES (:id, :name, 'token')"),
                        {"id": row_id, "name": name},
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
        result = conn.execute(sa.text(f"SELECT * FROM {prefix}secrets ORDER BY id"))
        return list(result.keys()), [tuple(row) for row in result]


def test_the_prefix_is_the_one_the_integration_service_names_its_keys_with():
    """The migration freezes the prefix (it never imports application code); this
    pins it to the name every stored key carries, `webhook-signing-key-<id>`."""
    source = _MIGRATION_PATH.read_text()
    assert 'WEBHOOK_KEY_PREFIX = "webhook-signing-key-"' in source
    assert 'WEBHOOK_KEY_MANAGER = "integration"' in source


@pytest.mark.parametrize("schema", [None, "secrets"], ids=["no-schema", "schema"])
def test_upgrade_marks_exactly_the_rows_whose_name_starts_with_the_prefix(
    make_engine, monkeypatch, schema
):
    migration = _load(monkeypatch, schema)
    engine = make_engine(schema)
    prefix = f"{schema}." if schema else ""

    _run(engine, migration.upgrade)

    columns, rows = _table(engine, prefix)
    assert columns == ["id", "name", "type", "managed_by"]
    assert [(r[1], r[3]) for r in rows] == [
        (name, "integration" if marked else None) for name, marked in _ROWS
    ]
    if schema:
        # The decoy table in `main` is untouched: the upgrade wrote only the schema.
        decoy_columns, _ = _table(engine, "main.")
        assert "managed_by" not in decoy_columns


@pytest.mark.parametrize("schema", [None, "secrets"], ids=["no-schema", "schema"])
def test_downgrade_drops_the_column_and_keeps_every_row(make_engine, monkeypatch, schema):
    migration = _load(monkeypatch, schema)
    engine = make_engine(schema)
    prefix = f"{schema}." if schema else ""
    _run(engine, migration.upgrade)

    _run(engine, migration.downgrade)

    columns, rows = _table(engine, prefix)
    assert columns == ["id", "name", "type"]
    assert [r[1] for r in rows] == [name for name, _ in _ROWS]


def test_the_revision_follows_0002():
    module = importlib.util.module_from_spec(
        importlib.util.spec_from_file_location("secrets_migration_0003_chain", _MIGRATION_PATH)
    )
    module.__spec__.loader.exec_module(module)
    assert (module.revision, module.down_revision) == ("0003", "0002")
