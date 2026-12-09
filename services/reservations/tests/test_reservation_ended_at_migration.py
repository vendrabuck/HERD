"""Migration 0022 (issue #1938): reservations.ended_at and its fill for ended rows.

0022 adds the column nullable with no default, then sets it to
`purpose_classify_requested_at` on every COMPLETED, CANCELLED, or FAILED row that holds
that stamp and has no `ended_at` yet; a terminal row without the stamp and every live
row stay NULL. The downgrade drops the column. The upgrade runs for real through
Alembic's Operations against an in-memory SQLite table (the shape of
test_pending_prune_attempt_time_migration.py) seeded with every status, with and
without the stamp; its offline SQL is checked per dialect with and without
DB_SCHEMA; the column it adds is compared with the model's. The Postgres run, on a
used database with the native enum, is test_reservation_ended_at_migration_live_pg.py.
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
_MIGRATION_PATH = _RES_DIR / "migrations" / "versions" / "0022_reservation_ended_at.py"
_spec = importlib.util.spec_from_file_location("reservation_ended_at", _MIGRATION_PATH)
_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_migration)

_COLUMN = "ended_at"
STAMP = "2026-11-19 10:00:00.000000"
_TERMINAL = {"COMPLETED", "CANCELLED", "FAILED"}

# (row id, status, stamp): every status, with and without the stamp.
_ROWS = [
    (f"{status.value.lower()}-{'stamped' if stamped else 'bare'}", status.value, stamped)
    for status in ReservationStatus
    for stamped in (True, False)
]


def _expected() -> dict[str, str | None]:
    return {
        row_id: (STAMP if status in _TERMINAL and stamped else None)
        for row_id, status, stamped in _ROWS
    }


@pytest.fixture
def make_engine():
    """Seeded engines, disposed at teardown (an undisposed SQLite connection is a
    ResourceWarning, which filterwarnings = ["error"] fails on)."""
    engines: list[sa.Engine] = []

    def _make(schema: str | None = None) -> sa.Engine:
        engine = sa.create_engine("sqlite://")
        prefixes = ["main.", f"{schema}."] if schema else [""]
        with engine.begin() as conn:
            if schema:
                conn.exec_driver_sql(f"ATTACH DATABASE ':memory:' AS {schema}")
            for prefix in prefixes:
                conn.exec_driver_sql(
                    f"CREATE TABLE {prefix}reservations (id TEXT PRIMARY KEY,"
                    " status TEXT NOT NULL, purpose_classify_requested_at TEXT)"
                )
                for row_id, status, stamped in _ROWS:
                    conn.execute(
                        sa.text(f"INSERT INTO {prefix}reservations VALUES (:id, :s, :r)"),
                        {"id": row_id, "s": status, "r": STAMP if stamped else None},
                    )
        engines.append(engine)
        return engine

    yield _make
    for engine in engines:
        engine.dispose()


def _run(engine: sa.Engine, step) -> None:
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            step()


def _ended(engine: sa.Engine, schema: str | None = None) -> dict[str, str | None]:
    prefix = f"{schema}." if schema else ""
    with engine.connect() as conn:
        rows = conn.exec_driver_sql(f"SELECT id, {_COLUMN} FROM {prefix}reservations").all()
    return dict(rows)


def _columns(engine: sa.Engine, schema: str | None = None) -> dict[str, dict]:
    return {c["name"]: c for c in sa.inspect(engine).get_columns("reservations", schema=schema)}


def test_upgrade_fills_exactly_the_ended_rows_that_hold_a_stamp(make_engine):
    engine = make_engine()

    _run(engine, _migration.upgrade)

    column = _columns(engine)[_COLUMN]
    assert column["nullable"] is True
    assert column["default"] is None
    assert isinstance(column["type"], sa.DateTime)
    assert _ended(engine) == _expected()
    # Both outcomes are present: three filled rows, nine NULL.
    assert sum(v is not None for v in _ended(engine).values()) == 3


def test_the_fill_leaves_a_value_already_set(make_engine):
    """The fill writes only rows whose `ended_at` is NULL: run on a table that already
    has the column with a value, it keeps that value."""
    engine = make_engine()
    _run(engine, _migration.upgrade)
    earlier = "2026-11-18 09:00:00.000000"
    with engine.begin() as conn:
        conn.exec_driver_sql(
            f"UPDATE reservations SET {_COLUMN} = '{earlier}' WHERE id = 'completed-stamped'"
        )
        # The upgrade's UPDATE, as its offline SQL on SQLite writes it.
        conn.exec_driver_sql(_offline("sqlite", _migration.upgrade)[1])
    assert _ended(engine) == {**_expected(), "completed-stamped": earlier}


def test_downgrade_drops_the_column_and_keeps_the_rows_and_a_second_upgrade_fills_again(
    make_engine,
):
    engine = make_engine()
    _run(engine, _migration.upgrade)

    _run(engine, _migration.downgrade)

    assert _COLUMN not in _columns(engine)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM reservations").scalar_one() == len(_ROWS)

    _run(engine, _migration.upgrade)
    assert _ended(engine) == _expected()


def test_upgrade_honours_db_schema(monkeypatch, make_engine):
    """The chain qualifies the table with DB_SCHEMA (read at import as `_schema`); an
    attached SQLite database stands in for the schema, and a decoy `main.reservations`
    with the same rows must come through without the column."""
    monkeypatch.setattr(_migration, "_schema", "reservations")
    engine = make_engine(schema="reservations")

    _run(engine, _migration.upgrade)

    assert _ended(engine, schema="reservations") == _expected()
    assert _COLUMN not in _columns(engine, schema="main")


def _offline(dialect: str, step) -> list[str]:
    buf = io.StringIO()
    ctx = MigrationContext.configure(
        dialect_name=dialect, opts={"as_sql": True, "output_buffer": buf}
    )
    with Operations.context(ctx):
        step()
    return [" ".join(s.split()) for s in buf.getvalue().split(";") if s.strip()]


@pytest.mark.parametrize("schema", [None, "reservations"])
def test_offline_sql_on_postgres_is_one_add_one_fill_and_one_drop(monkeypatch, schema):
    monkeypatch.setattr(_migration, "_schema", schema)
    table = f"{schema}.reservations" if schema else "reservations"

    assert _offline("postgresql", _migration.upgrade) == [
        f"ALTER TABLE {table} ADD COLUMN {_COLUMN} TIMESTAMP WITH TIME ZONE",
        f"UPDATE {table} SET {_COLUMN} = purpose_classify_requested_at"
        " WHERE CAST(status AS TEXT) IN ('COMPLETED', 'CANCELLED', 'FAILED')"
        f" AND {_COLUMN} IS NULL AND purpose_classify_requested_at IS NOT NULL",
    ]
    assert _offline("postgresql", _migration.downgrade) == [
        f"ALTER TABLE {table} DROP COLUMN {_COLUMN}"
    ]


def test_the_fill_names_every_terminal_status_and_no_other():
    """The UPDATE's status list is exactly the statuses the claim helper treats as
    terminal, so a status added to one and not the other fails here."""
    from app.services.reservation_service import _TERMINAL_STATUSES

    fill = _offline("postgresql", _migration.upgrade)[1]
    named = {s.value for s in ReservationStatus if f"'{s.value}'" in fill}
    assert named == {s.value for s in _TERMINAL_STATUSES}


def test_the_migration_adds_the_column_the_model_declares():
    """Model and migration agree: a timezone-aware DateTime, nullable, no default or
    server default, not indexed, not part of any index on the table."""
    column = Reservation.__table__.c[_COLUMN]
    assert isinstance(column.type, sa.DateTime) and column.type.timezone is True
    assert column.nullable is True
    assert column.default is None and column.server_default is None
    assert column.onupdate is None
    assert not column.index
    assert all(_COLUMN not in index.columns for index in Reservation.__table__.indexes)


def test_reservations_chain_is_linear_and_0022_is_the_head_revising_0021():
    cfg = Config(str(_RES_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(_RES_DIR / "migrations"))
    # An unset path_separator is a DeprecationWarning, which
    # filterwarnings = ["error"] turns into a failure.
    cfg.set_main_option("path_separator", "os")
    script = ScriptDirectory.from_config(cfg)

    assert script.get_heads() == ["0022"]
    assert script.get_revision("0022").down_revision == "0021"
    on_disk = {p.stem.split("_", 1)[0] for p in (_RES_DIR / "migrations" / "versions").glob("*.py")}
    assert {r.revision for r in script.walk_revisions()} == on_disk
