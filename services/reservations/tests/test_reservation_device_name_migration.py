"""Migration 0026 (RES-CREATE-24): reservation_devices.device_name.

0026 adds the column nullable with no default (every existing row reads NULL, "name not
known") and drops it on downgrade. The upgrade runs for real through Alembic's Operations
against an in-memory SQLite table of the pre-0026 shape; its offline SQL is checked for
Postgres with and without DB_SCHEMA; the column is compared with the model's; and a
mapping without the column, the code of the release before, writes the upgraded table
beside this one. The Postgres run is `alembic upgrade head` in the pg-live gate setup and
the migration parity suite.
"""

from __future__ import annotations

import importlib.util
import io
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from app.models.reservation import DEVICE_NAME_MAX_LENGTH, ReservationDevice
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship

_RES_DIR = Path(__file__).resolve().parent.parent
_MIGRATION_PATH = _RES_DIR / "migrations" / "versions" / "0026_reservation_device_name.py"
_spec = importlib.util.spec_from_file_location("reservation_device_name", _MIGRATION_PATH)
_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_migration)


class _OldBase(DeclarativeBase):
    pass


class _OldReservation(_OldBase):
    """The release before 0026, cut to the columns the device set needs."""

    __tablename__ = "reservations"
    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True)
    devices: Mapped[list[_OldDevice]] = relationship(cascade="all, delete-orphan")


class _OldDevice(_OldBase):
    __tablename__ = "reservation_devices"
    reservation_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("reservations.id"), primary_key=True
    )
    device_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True)


KEPT, GONE, ADDED = (uuid.UUID(int=n) for n in (1, 2, 3))
RESERVATION = uuid.UUID(int=9)


@pytest.fixture
def engine():
    """A database of the pre-0026 shape holding one reservation of two devices."""
    engine = sa.create_engine("sqlite://")
    _OldBase.metadata.create_all(engine)
    with Session(engine) as db:
        devices = [_OldDevice(device_id=KEPT), _OldDevice(device_id=GONE)]
        db.add(_OldReservation(id=RESERVATION, devices=devices))
        db.commit()
    yield engine
    engine.dispose()


def _run(engine: sa.Engine, step) -> None:
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            step()


def _columns(engine: sa.Engine) -> dict[str, dict]:
    return {c["name"]: c for c in sa.inspect(engine).get_columns("reservation_devices")}


def _names(engine: sa.Engine) -> dict[uuid.UUID, str | None]:
    with engine.connect() as conn:
        rows = conn.exec_driver_sql("SELECT device_id, device_name FROM reservation_devices").all()
    return {uuid.UUID(device_id): name for device_id, name in rows}


def test_upgrade_adds_one_nullable_column_every_existing_row_reads_null(engine):
    _run(engine, _migration.upgrade)

    column = _columns(engine)["device_name"]
    assert (column["nullable"], column["default"]) == (True, None)
    assert _names(engine) == {KEPT: None, GONE: None}


def test_downgrade_drops_the_column_and_keeps_the_rows_then_upgrades_again(engine):
    _run(engine, _migration.upgrade)
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE reservation_devices SET device_name = 'fw-01'")

    _run(engine, _migration.downgrade)
    assert "device_name" not in _columns(engine)

    _run(engine, _migration.upgrade)
    assert _names(engine) == {KEPT: None, GONE: None}


def test_a_replica_of_the_release_before_writes_the_upgraded_table(engine):
    """Its device edit, which replaces the whole collection: the membership it inserts has
    no name and the one it keeps keeps its own."""
    _run(engine, _migration.upgrade)
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE reservation_devices SET device_name = 'fw-01'")

    with Session(engine) as db:
        row = db.get(_OldReservation, RESERVATION)
        row.devices = [_OldDevice(device_id=KEPT), _OldDevice(device_id=ADDED)]
        db.commit()

    assert _names(engine) == {KEPT: "fw-01", ADDED: None}


@pytest.mark.parametrize("schema", [None, "reservations"])
def test_offline_sql_on_postgres_is_one_add_and_one_drop(monkeypatch, schema):
    """No default, no NOT NULL, no index, no backfill: no row is rewritten."""
    monkeypatch.setattr(_migration, "_schema", schema)
    table = f"{schema}.reservation_devices" if schema else "reservation_devices"

    def offline(step) -> str:
        buf = io.StringIO()
        ctx = MigrationContext.configure(
            dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buf}
        )
        with Operations.context(ctx):
            step()
        return " ".join(buf.getvalue().split())

    assert offline(_migration.upgrade) == (
        f"ALTER TABLE {table} ADD COLUMN device_name VARCHAR(255);"
    )
    assert offline(_migration.downgrade) == f"ALTER TABLE {table} DROP COLUMN device_name;"


def test_the_model_has_the_column_the_migration_adds():
    column = ReservationDevice.__table__.c.device_name
    assert column.nullable and column.server_default is None
    assert isinstance(column.type, sa.String)
    assert column.type.length == DEVICE_NAME_MAX_LENGTH == 255


def test_reservations_chain_is_linear_and_ends_with_0025_to_0031():
    cfg = Config(str(_RES_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(_RES_DIR / "migrations"))
    # An unset path_separator is a DeprecationWarning, which
    # filterwarnings = ["error"] turns into a failure.
    cfg.set_main_option("path_separator", "os")
    script = ScriptDirectory.from_config(cfg)

    assert script.get_heads() == ["0031"]
    assert script.get_revision("0031").down_revision == "0030"
    assert script.get_revision("0030").down_revision == "0029"
    assert script.get_revision("0029").down_revision == "0028"
    assert script.get_revision("0028").down_revision == "0027"
    assert script.get_revision("0027").down_revision == "0026"
    assert script.get_revision("0026").down_revision == "0025"
    on_disk = {p.stem.split("_", 1)[0] for p in (_RES_DIR / "migrations" / "versions").glob("*.py")}
    assert {r.revision for r in script.walk_revisions()} == on_disk
