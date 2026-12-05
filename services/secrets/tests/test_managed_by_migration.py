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
prefix are marked. The case decoys catch a `LIKE` form of the match only here, since
SQLite's `LIKE` ignores ASCII case; on Postgres a `LIKE` of this prefix, which holds no
wildcard character, marks the same rows as the `substr` comparison, so no decoy can
tell them apart there, and the `substr` form is the one that is right on both. The
Postgres run of the same file is the migration parity suite
(`services/common/tests/test_migration_model_parity_live_pg.py`).
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.services.managed import MANAGED_SECRET_SHAPES

_MIGRATION_PATH = (
    Path(__file__).resolve().parent.parent / "migrations" / "versions" / "0003_secret_managed_by.py"
)
_INTEGRATION_SIGNING_KEYS = (
    Path(__file__).resolve().parents[3]
    / "services"
    / "integration"
    / "app"
    / "services"
    / "signing_keys.py"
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


def _module_constant(path: Path, name: str):
    """The literal a module-level `name = <literal>` assigns in `path`, read without
    importing the module (another service's code is not importable here)."""
    for node in ast.parse(path.read_text()).body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == name
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{path.name} assigns no module-level {name}")


def test_the_prefix_is_the_one_the_integration_service_names_its_keys_with(monkeypatch):
    """Three definitions, one per place that may not import another's code: the
    migration's frozen prefix, the secrets service's shape for its `integration`
    manager, and the integration service's own name prefix, manager name, and data
    field (read from its source). All three agree."""
    migration = _load(monkeypatch, None)
    shape = MANAGED_SECRET_SHAPES["integration"]
    integration_prefix = _module_constant(_INTEGRATION_SIGNING_KEYS, "SIGNING_KEY_NAME_PREFIX")
    assert integration_prefix == "webhook-signing-key-"
    assert migration.WEBHOOK_KEY_PREFIX == shape.name_prefix == integration_prefix
    assert migration.WEBHOOK_KEY_MANAGER == "integration"
    assert _module_constant(_INTEGRATION_SIGNING_KEYS, "MANAGED_BY") == "integration"
    assert shape.data_keys == {_module_constant(_INTEGRATION_SIGNING_KEYS, "SIGNING_KEY_FIELD")}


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
