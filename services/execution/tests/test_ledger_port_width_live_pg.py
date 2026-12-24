"""Postgres-live proof that the wiring ledgers store a port name as wide as cabling and
inventory hold one (issue #1822, WIRE-LEDGER-18), and that migration 0025, which widened
their port columns from 128 to 255 characters, is safe on a populated table.

The unit suites run on SQLite, which stores a string of any length in a `varchar(n)`
column, so only PostgreSQL shows the refusal (SQLSTATE 22001) the ledger writes met
before the fix:

- `record_l1_connect`, `record_l1_failed`, and `record_l2_membership_active` store rows
  whose port names are 255 characters (of one, two, and four UTF-8 bytes each), the
  width of `connections.port_a`, `port_b`, and `ports.name`, and a 256-character name is
  still refused, so the column is the bound. Run against a schema at revision 0024 they
  fail with SQLSTATE 22001.
- Migration 0025, run in a scratch schema of its own whose two ledger tables are first
  brought to the 0024 shape and filled with rows of every status and port names up to
  128 characters: the upgrade leaves every row exactly as it was and takes a 255-character
  name after; it rewrites neither table (each keeps its `pg_class.relfilenode`), rebuilds
  the two partial unique indexes over the port columns (`uq_l1_active_per_switch_pair`,
  `uq_l2_active_per_switch_port_vlan`, a new relfilenode each), and keeps every other
  index's file; a downgrade while a row holds a name longer than 128 characters fails
  with SQLSTATE 22001 and changes nothing; with no such row it narrows the columns back,
  dropping only the trailing spaces past 128 characters of a name longer by its spaces.
  The whole test runs in one transaction that is rolled back, scratch schema included.
- The execution schema the suite connects to (migrated by the chain) has the three
  columns at the model's width.

Used ledger (issue #819, docs/specs/TESTING.md): in the gate this suite runs against the
gate's already-used execution schema. The record tests write only under random
reservation and switch ids, snapshot every l1_connection_assignments,
l2_port_assignments, and vlan_assignments row they do not own before and after and
assert nothing changed, and delete their own rows in a finally. The migration test never
touches the execution schema.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.models.execution_run import PORT_MAX_LENGTH
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.vlan_assignment import VlanAssignment
from app.services.l1_assignment_service import record_l1_connect, record_l1_failed
from app.services.l2_membership_service import record_l2_membership_active
from herd_common.db_refusal import sqlstate_of
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._ledger_live_key_index import LIVE_INDEXES

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

EXECUTION_SCHEMA = "execution"
# cabling's connections.port_a and port_b, and inventory's ports.name.
PORT_NAME_LIMIT = 255
# Hides a FAILED row from the gate stack's own retry tick (default cap 10).
HIDDEN_ATTEMPTS = 1_000_000
_LEDGER_COLUMNS = (
    ("l1_connection_assignments", "port_a"),
    ("l1_connection_assignments", "port_b"),
    ("l2_port_assignments", "port"),
)

_MIGRATION_PATH = (
    Path(__file__).resolve().parent.parent
    / "migrations"
    / "versions"
    / "0025_ledger_port_columns_255.py"
)
_spec = importlib.util.spec_from_file_location("ledger_port_columns_255", _MIGRATION_PATH)
_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_migration)


def _name(char: str, prefix: str) -> str:
    """A port name of exactly PORT_NAME_LIMIT characters, unique by `prefix`."""
    return prefix + char * (PORT_NAME_LIMIT - len(prefix))


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def pg_engine():
    engine = create_async_engine(
        PG_DSN,
        connect_args={"server_settings": {"search_path": EXECUTION_SCHEMA, "lock_timeout": "5s"}},
    )
    await assert_connected_schema(engine, EXECUTION_SCHEMA)
    yield engine
    await engine.dispose()


@pytest.fixture
def session_factory(pg_engine):
    return async_sessionmaker(pg_engine, expire_on_commit=False)


async def _foreign_snapshot(session_factory, own: set[uuid.UUID]) -> dict:
    snapshot = {}
    async with session_factory() as s:
        for model in (L1ConnectionAssignment, L2PortAssignment, VlanAssignment):
            rows = (
                await s.execute(
                    select(model.__table__)
                    .where(model.reservation_id.not_in(own))
                    .order_by(model.id)
                )
            ).all()
            snapshot[model.__tablename__] = [tuple(r) for r in rows]
    return snapshot


async def _delete_own(session_factory, own: set[uuid.UUID]) -> None:
    async with session_factory() as s:
        for model in (
            L1ConnectionAssignment,
            L2PortAssignment,
            VlanAssignment,
            ReservationWiringState,
        ):
            await s.execute(delete(model).where(model.reservation_id.in_(own)))
        await s.commit()


async def test_the_execution_schema_has_the_ledger_port_columns_at_the_model_width(pg_engine):
    async with pg_engine.connect() as conn:
        widths = {
            (table, column): (
                await conn.execute(
                    text(
                        "SELECT character_maximum_length FROM information_schema.columns "
                        "WHERE table_schema = :s AND table_name = :t AND column_name = :c"
                    ),
                    {"s": EXECUTION_SCHEMA, "t": table, "c": column},
                )
            ).scalar_one()
            for table, column in _LEDGER_COLUMNS
        }
    assert widths == dict.fromkeys(_LEDGER_COLUMNS, PORT_MAX_LENGTH)
    assert PORT_MAX_LENGTH == PORT_NAME_LIMIT
    assert L1ConnectionAssignment.__table__.c.port_a.type.length == PORT_MAX_LENGTH
    assert L1ConnectionAssignment.__table__.c.port_b.type.length == PORT_MAX_LENGTH
    assert L2PortAssignment.__table__.c.port.type.length == PORT_MAX_LENGTH


@pytest.mark.parametrize("char", ["p", "é", "\U0001f600"], ids=["ascii", "2-byte", "4-byte"])
async def test_l1_connect_and_failure_store_port_names_of_the_full_width(session_factory, char):
    reservation = uuid.uuid4()
    switch = uuid.uuid4()
    own = {reservation}
    before = await _foreign_snapshot(session_factory, own)
    try:
        a, b = _name(char, "a-"), _name(char, "b-")
        async with session_factory() as s:
            row = await record_l1_connect(s, reservation, switch, a, b)
        assert row is not None
        c, d = _name(char, "c-"), _name(char, "d-")
        async with session_factory() as s:
            failed = await record_l1_failed(
                s, reservation, switch, c, d, HIDDEN_ATTEMPTS, "ConnectError", intended="ACTIVE"
            )
        assert failed is not None
        async with session_factory() as s:
            stored = {
                (r.status, r.port_a, r.port_b)
                for r in (
                    await s.execute(
                        select(L1ConnectionAssignment).where(
                            L1ConnectionAssignment.reservation_id == reservation
                        )
                    )
                ).scalars()
            }
        assert stored == {("ACTIVE", *sorted((a, b))), ("FAILED", *sorted((c, d)))}
        assert {len(v) for _, *ports in stored for v in ports} == {PORT_NAME_LIMIT}

        # One character more than the column is still refused: the column is the bound.
        async with session_factory() as s:
            s.add(
                L1ConnectionAssignment(
                    reservation_id=reservation,
                    switch_device_id=switch,
                    port_a=a + "x",
                    port_b=b,
                    status="RELEASED",
                )
            )
            with pytest.raises(DBAPIError) as caught:
                await s.flush()
            await s.rollback()
        assert sqlstate_of(caught.value) == "22001"
        assert await _foreign_snapshot(session_factory, own) == before
    finally:
        await _delete_own(session_factory, own)


@pytest.mark.parametrize("char", ["p", "é", "\U0001f600"], ids=["ascii", "2-byte", "4-byte"])
async def test_an_l2_join_stores_a_port_name_of_the_full_width(session_factory, char):
    reservation = uuid.uuid4()
    switch = uuid.uuid4()
    own = {reservation}
    before = await _foreign_snapshot(session_factory, own)
    try:
        async with session_factory() as s:
            allocation = VlanAssignment(
                reservation_id=reservation,
                fabric_id=uuid.uuid4(),
                vlan_id=3999,
                switch_device_ids=[str(switch)],
                defined_switch_ids=[str(switch)],
                created_switch_ids=[str(switch)],
                status="ACTIVE",
            )
            s.add(allocation)
            await s.commit()
        port = _name(char, "e-")
        async with session_factory() as s:
            row = await record_l2_membership_active(s, reservation, allocation.id, switch, port)
        assert row is not None
        async with session_factory() as s:
            stored = (
                await s.execute(
                    select(L2PortAssignment.status, L2PortAssignment.port).where(
                        L2PortAssignment.reservation_id == reservation
                    )
                )
            ).all()
        assert [tuple(r) for r in stored] == [("ACTIVE", port)]
        assert await _foreign_snapshot(session_factory, own) == before
    finally:
        await _delete_own(session_factory, own)


async def _widths(conn, schema: str) -> dict:
    rows = await conn.execute(
        text(
            "SELECT table_name, column_name, character_maximum_length "
            "FROM information_schema.columns WHERE table_schema = :s "
            "AND (table_name, column_name) IN (('l1_connection_assignments', 'port_a'), "
            "('l1_connection_assignments', 'port_b'), ('l2_port_assignments', 'port'))"
        ),
        {"s": schema},
    )
    return {(t, c): n for t, c, n in rows}


async def _rows(conn) -> list:
    out = []
    for table in ("l1_connection_assignments", "l2_port_assignments"):
        out.append(
            [
                tuple(r)
                for r in (await conn.execute(text(f"SELECT * FROM {table} ORDER BY id"))).all()
            ]
        )
    return out


# The indexes over a ledger port column; partial, so PostgreSQL rebuilds them when the
# column's type changes (a partial index is never reused across a type change).
_REBUILT_INDEXES = {"uq_l1_active_per_switch_pair", "uq_l2_active_per_switch_port_vlan"}
_LEDGER_TABLES = {"l1_connection_assignments", "l2_port_assignments"}


async def _relfilenodes(conn, schema: str) -> dict[str, tuple[str, int]]:
    """name to (relkind, relfilenode) of every table and index in `schema`: the file
    a relation's rows live in, which changes when the relation is rewritten or rebuilt."""
    rows = await conn.execute(
        text(
            "SELECT c.relname, c.relkind, c.relfilenode FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :s AND c.relkind IN ('r', 'i')"
        ),
        {"s": schema},
    )
    return {name: (kind, node) for name, kind, node in rows}


def _run(sync_conn, step) -> None:
    with Operations.context(MigrationContext.configure(sync_conn)):
        step()


async def test_migration_0025_widens_a_populated_ledger_and_leaves_every_row(pg_engine):
    scratch = f"ledger_0025_{uuid.uuid4().hex[:12]}"
    async with pg_engine.connect() as conn:
        trans = await conn.begin()
        try:
            await conn.execute(text(f'CREATE SCHEMA "{scratch}"'))
            await conn.execute(text(f'SET LOCAL search_path TO "{scratch}"'))
            await conn.run_sync(
                lambda c: L1ConnectionAssignment.metadata.create_all(
                    c, tables=[L1ConnectionAssignment.__table__, L2PortAssignment.__table__]
                )
            )
            # The ledgers as they stood before migration 0030 (issue #2029) built its
            # one-live-row indexes, which postdate the revision under test.
            for index in LIVE_INDEXES.values():
                await conn.execute(text(f"DROP INDEX {index}"))
            # The 0024 shape: the revision under test, run backwards on empty tables.
            assert _migration._schema is None
            await conn.run_sync(_run, _migration.downgrade)
            assert set((await _widths(conn, scratch)).values()) == {128}

            # Populate: every status, names of 1 to 128 characters of 1 to 4 bytes.
            names = ["x", "p" * 64, "é" * 127, "q" * 128, "\U0001f600" * 128]
            reservation, switch = uuid.uuid4(), uuid.uuid4()
            for i, (status, name) in enumerate(
                [(st, n) for st in ("ACTIVE", "FAILED", "RELEASED") for n in names]
            ):
                await conn.execute(
                    text(
                        "INSERT INTO l1_connection_assignments (id, reservation_id, "
                        "switch_device_id, port_a, port_b, status, intended, attempts, "
                        "last_error) VALUES (:id, :r, :s, :a, :b, :st, 'ACTIVE', :n, NULL)"
                    ),
                    {
                        "id": uuid.uuid4(),
                        "r": reservation,
                        "s": switch,
                        "a": name,
                        "b": f"{i}",
                        "st": status,
                        "n": i,
                    },
                )
                await conn.execute(
                    text(
                        "INSERT INTO l2_port_assignments (id, reservation_id, "
                        "vlan_assignment_id, switch_device_id, port, intended, status, "
                        "attempts) VALUES (:id, :r, :v, :s, :p, 'ACTIVE', :st, :n)"
                    ),
                    {
                        "id": uuid.uuid4(),
                        "r": reservation,
                        "v": uuid.uuid4(),
                        "s": switch,
                        "p": name,
                        "st": status,
                        "n": i,
                    },
                )
            before = await _rows(conn)
            assert [len(t) for t in before] == [15, 15]
            files_before = await _relfilenodes(conn, scratch)
            assert _REBUILT_INDEXES | _LEDGER_TABLES <= set(files_before)

            await conn.run_sync(_run, _migration.upgrade)
            # No row is rewritten: each ledger table keeps its file. The two partial
            # unique indexes over the port columns are rebuilt (a new file each); every
            # other index keeps its file.
            files_after = await _relfilenodes(conn, scratch)
            assert set(files_after) == set(files_before)
            changed = {name for name in files_before if files_after[name] != files_before[name]}
            assert changed == _REBUILT_INDEXES
            assert set((await _widths(conn, scratch)).values()) == {255}
            assert await _rows(conn) == before

            # A full-width name is now taken.
            wide = "w" * 255
            await conn.execute(
                text(
                    "INSERT INTO l2_port_assignments (id, reservation_id, vlan_assignment_id, "
                    "switch_device_id, port, intended, status, attempts) "
                    "VALUES (:id, :r, :v, :s, :p, 'ACTIVE', 'RELEASED', 0)"
                ),
                {"id": uuid.uuid4(), "r": reservation, "v": uuid.uuid4(), "s": switch, "p": wide},
            )
            after_wide = await _rows(conn)

            # A downgrade while a row is wider than 128 fails and changes nothing.
            savepoint = await conn.begin_nested()
            with pytest.raises(DBAPIError) as caught:
                await conn.run_sync(_run, _migration.downgrade)
            await savepoint.rollback()
            assert sqlstate_of(caught.value) == "22001"
            assert set((await _widths(conn, scratch)).values()) == {255}
            assert await _rows(conn) == after_wide

            # With no such row it narrows the columns back, every row kept, except that
            # trailing spaces past 128 characters are dropped (a name longer than 128
            # only by its trailing spaces does not stop the downgrade).
            await conn.execute(text("DELETE FROM l2_port_assignments WHERE port = :p"), {"p": wide})
            spaced_id = uuid.uuid4()
            await conn.execute(
                text(
                    "INSERT INTO l2_port_assignments (id, reservation_id, vlan_assignment_id, "
                    "switch_device_id, port, intended, status, attempts) "
                    "VALUES (:id, :r, :v, :s, :p, 'ACTIVE', 'RELEASED', 0)"
                ),
                {
                    "id": spaced_id,
                    "r": reservation,
                    "v": uuid.uuid4(),
                    "s": switch,
                    "p": "s" * 128 + "  ",
                },
            )
            await conn.run_sync(_run, _migration.downgrade)
            assert set((await _widths(conn, scratch)).values()) == {128}
            spaced = (
                await conn.execute(
                    text("SELECT port FROM l2_port_assignments WHERE id = :id"), {"id": spaced_id}
                )
            ).scalar_one()
            assert spaced == "s" * 128
            await conn.execute(
                text("DELETE FROM l2_port_assignments WHERE id = :id"), {"id": spaced_id}
            )
            assert await _rows(conn) == before
        finally:
            await trans.rollback()
    async with pg_engine.connect() as conn:
        exists = (
            await conn.execute(
                text("SELECT count(*) FROM information_schema.schemata WHERE schema_name = :s"),
                {"s": scratch},
            )
        ).scalar_one()
    assert exists == 0
