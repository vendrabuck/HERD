"""Postgres-live proof of migration 0023 (issue #1938) on a used database.

The SQLite suite (`test_reservation_ended_at_migration.py`) pins the rule; this one runs
the revision where the stack runs it: the native `reservationstatus` enum (the fill's
`CAST(status AS TEXT) IN ('COMPLETED', 'CANCELLED', 'FAILED')` casts each enum value to
text and compares it with text literals, never with an enum literal), a `timestamptz`
column, the table qualified with `DB_SCHEMA=reservations`,
and rows the test does not own. Inside one transaction the test seeds rows of every
status with and without `purpose_classify_requested_at`, runs the downgrade (the
column and every value in it are dropped), the upgrade (the column comes back and the
fill runs), and the pair again, and after each upgrade asserts every row, its own and
every foreign one, against the rule restated here: a COMPLETED, CANCELLED, or FAILED
row that holds a stamp reads the stamp, every other row reads NULL. Then it rolls the
transaction back, so the database keeps its own column and values and the test's rows
are gone.

Env contract identical to test_reservation_status_cas_live_pg.py:
    HERD_TEST_PG_DSN        SQLAlchemy asyncpg DSN of the database to use. Unset or
                            empty, the suite is skipped and connects to nothing; a
                            named database that does not answer skips it too.
    HERD_TEST_PG_REQUIRED   "1" (or any value not in ("", "0")) turns either skip
                            into an error at setup (herd_common.pg_live_suite).

Gate-ledger scoping (issue #819). The gate runs this suite against its ALREADY-USED
database, at the chain's head, while its reservations service runs. The test works
inside ONE transaction on one connection at REPEATABLE READ and rolls it back: its own
rows (a random user_id) are never committed, and the dropped and re-added column is
the database's own again after the rollback. The downgrade's DROP COLUMN takes the
table's ACCESS EXCLUSIVE lock and holds it until the rollback, a fraction of a second
in which the stack's reads and writes of `reservations` wait; `lock_timeout` is 5 s on
this connection, so a stack transaction that holds the table makes the test fail in
seconds instead of hanging. After the rollback the test checks, on a new connection,
that the column is there and none of its rows are.

The engine pins search_path to the reservations schema.
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

_CONNECT_ARGS = {"server_settings": {"search_path": "reservations"}}

_MIGRATION_PATH = (
    Path(__file__).resolve().parent.parent
    / "migrations"
    / "versions"
    / "0023_reservation_ended_at.py"
)
_spec = importlib.util.spec_from_file_location("reservation_ended_at", _MIGRATION_PATH)
_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_migration)

_STATUSES = ["PENDING", "PENDING_PROVISION", "ACTIVE", "COMPLETED", "CANCELLED", "FAILED"]
_TERMINAL = {"COMPLETED", "CANCELLED", "FAILED"}


def _make_engine():
    return create_async_engine(PG_DSN, connect_args=_CONNECT_ARGS)


pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def pg_engine():
    engine = _make_engine()
    await assert_connected_schema(engine, "reservations")
    yield engine
    await engine.dispose()


def _expected(status: str, stamp: datetime | None) -> datetime | None:
    """0023's rule, restated so the test does not take its expectation from the
    migration under test."""
    return stamp if status in _TERMINAL and stamp is not None else None


async def _rows(conn, user_id: uuid.UUID, *, own: bool, with_ended_at: bool = True) -> dict:
    op = "=" if own else "<>"
    ended = ", ended_at" if with_ended_at else ""
    result = await conn.execute(
        text(
            "SELECT id, status::text AS status, purpose_classify_requested_at AS stamp"
            f"{ended} FROM reservations WHERE user_id {op} :u"
        ),
        {"u": user_id},
    )
    return {r.id: tuple(r[1:]) for r in result}


async def _has_column(conn) -> bool:
    return (
        await conn.execute(
            text(
                "SELECT count(*) FROM information_schema.columns WHERE table_schema ="
                " 'reservations' AND table_name = 'reservations' AND column_name = 'ended_at'"
            )
        )
    ).scalar_one() == 1


def _run(step):
    def _sync(sync_conn) -> None:
        with Operations.context(MigrationContext.configure(sync_conn)):
            step()

    return _sync


async def test_migration_0023_fills_exactly_the_ended_rows_that_hold_a_stamp_on_a_used_database(
    pg_engine, monkeypatch
):
    # Qualified the way the stack runs it (DB_SCHEMA=reservations).
    monkeypatch.setattr(_migration, "_schema", "reservations")
    user_id = uuid.uuid4()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    stamp = now - timedelta(minutes=30, microseconds=-123456)

    async with pg_engine.connect() as conn:
        await conn.execution_options(isolation_level="REPEATABLE READ")
        trans = await conn.begin()
        try:
            await conn.execute(text("SET LOCAL lock_timeout = '5s'"))
            assert await _has_column(conn)
            for status in _STATUSES:
                for stamped in (True, False):
                    await conn.execute(
                        text(
                            "INSERT INTO reservations (id, user_id, topology_type, start_time,"
                            " end_time, status, purpose_classify_requested_at,"
                            " purpose_classify_attempts) VALUES (:id, :u, 'PHYSICAL', :s, :e,"
                            " CAST(:st AS reservationstatus), :r, 0)"
                        ),
                        {
                            "id": uuid.uuid4(),
                            "u": user_id,
                            "s": now - timedelta(hours=3),
                            "e": now + timedelta(hours=1),
                            "st": status,
                            "r": stamp if stamped else None,
                        },
                    )
            own = await _rows(conn, user_id, own=True, with_ended_at=False)
            foreign = await _rows(conn, user_id, own=False, with_ended_at=False)
            assert len(own) == 2 * len(_STATUSES)
            own_expected = {rid: (s, st, _expected(s, st)) for rid, (s, st) in own.items()}
            foreign_expected = {rid: (s, st, _expected(s, st)) for rid, (s, st) in foreign.items()}
            # Both outcomes are present among this test's own rows.
            assert sum(e is not None for _, _, e in own_expected.values()) == 3

            for _ in range(2):
                await conn.run_sync(_run(_migration.downgrade))
                assert not await _has_column(conn)
                assert await _rows(conn, user_id, own=True, with_ended_at=False) == own
                await conn.run_sync(_run(_migration.upgrade))
                assert await _has_column(conn)
                assert await _rows(conn, user_id, own=True) == own_expected
                assert await _rows(conn, user_id, own=False) == foreign_expected
        finally:
            await trans.rollback()

    async with pg_engine.connect() as conn:
        assert await _has_column(conn)
        assert await _rows(conn, user_id, own=True) == {}
