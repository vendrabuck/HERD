"""Postgres-live proof that an empty pending fork-prune marker is SQL NULL (issue #1522).

`reservations.pending_fork_prune_device_ids` is a `json` column. Declared as plain
`JSON`, SQLAlchemy stored a Python None (an explicit None at insert, and every clear's
`remaining or None`) as the JSON literal "null", which matches the pending-prune
reconciler's `IS NOT NULL` filter; the reconciler then kept selecting every cleared row
and starved new markers once 20 existed. The model now declares
`JSON(none_as_null=True)`, migration 0018 rewrites the rows stored before, and the
reconciler heals any non-actionable marker it still selects. The SQLite suites
(test_pending_fork_prune.py, test_pending_fork_prune_sql_null_migration.py) pin all
three; this suite proves them on the real column type:

  - every ORM write that empties or never sets the marker stores SQL NULL, a partial
    clear stores the rest as a list, and the reconciler's real statement selects
    exactly the rows that still hold a list;
  - the heal stores SQL NULL for a JSON "null" (which loads as None, so an attribute
    assignment of None would write nothing) and for a corrupt non-list value, and
    leaves a real list alone;
  - the heal holds the row lock from its re-read to its UPDATE, so a second
    connection's write of a real list in that window waits for the heal's commit
    (here it is refused by its lock_timeout) instead of being nulled;
  - migration 0018's upgrade, schema-qualified as the stack runs it, turns JSON "null"
    and an empty list (whatever their spacing) into SQL NULL without converting any
    row to jsonb, leaves every other row byte for byte (`["\\u0000"]`, which a
    `::jsonb` cast refuses, included), and is a no-op the second time;
  - the reconciler's order by attempt time (issue #1528): never-stamped rows first
    (Postgres sorts NULLs last on ASC, SQLite first, so only this server shows the
    explicit NULLS FIRST is needed), ties by updated_at and then id, and the rotation
    that takes a 21st marker on tick 2 behind 20 whose prune keeps failing, without
    moving their updated_at or touching a bystander row;
  - the attempt stamp waits for a concurrent status compare-and-swap's row lock and
    then writes only its column, so the CAS's status and updated_at survive it.

Env contract identical to test_reservation_status_cas_live_pg.py:
    HERD_TEST_PG_DSN        SQLAlchemy asyncpg DSN of the database to use. Unset or
                            empty, the suite is skipped and connects to nothing; a
                            named database that does not answer skips it too.
    HERD_TEST_PG_REQUIRED   "1" (or any value not in ("", "0")) turns either skip
                            into an error at setup (herd_common.pg_live_suite).

Gate-ledger scoping (issue #819). The gate runs this suite against its ALREADY-USED
database while its reservations service's sweeper runs. Every test but the lock test
and the stamp-wait test
(`test_the_stamp_waits_for_a_concurrent_status_cas_and_keeps_what_it_wrote`, which
commits one PENDING row of its own that no sweep step touches and deletes it in a
`finally`; its docstring says why)
works inside ONE transaction on one connection, at REPEATABLE READ, and rolls it back:
its own rows (a random user_id) are never committed, so the live sweeper never sees
them and nothing needs deleting, and the production clear's and heal's own sessions
join that transaction through savepoints. The lock test
(`test_the_heal_holds_the_row_lock_from_its_re_read_to_its_update`) needs a heal that
commits and a writer on a second connection, so it commits ONE row of its own (a
COMPLETED reservation under a random id and user_id holding JSON "null"), writes no
other row, and deletes its row in a `finally`; the live sweeper may heal that row
first, which the test is built to tolerate (its docstring says how), and the heal
holds that row's lock for about one second. Inside each rolled-back transaction (a
fixed snapshot) every foreign row's marker is compared exactly before and after: the
ORM test and the other heal test must leave all of them as they were, and the
migration test must change exactly the foreign rows holding an empty form (to SQL
NULL; a database built by this code holds none, a database written before it may).
The migration's UPDATE holds row locks on those rows until the rollback, a few
milliseconds. After every test (the rollback, or the lock test's delete) the
committed markers of the foreign rows that existed before the test are compared with
a snapshot taken then, by `tests/_prune_marker_snapshot.py`'s
`foreign_marker_violations`: a row that was SQL NULL must still be; a row holding any
other non-list or empty value must be unchanged or SQL NULL (the running sweeper's
heal); a row holding a list may change (the running sweeper may prune it); rows
created or deleted meanwhile are ignored.

The engine pins search_path to the reservations schema: the models are mapped
schema-less by the SQLite-oriented conftest.
"""

from __future__ import annotations

import asyncio
import importlib.util
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.config import settings
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.services.reservation_service import (
    _claim_status_transition,
    _clear_pending_fork_prune,
    _heal_non_actionable_prune_marker,
    _prune_marker_actionable,
    _stamp_pending_prune_attempt,
)
from app.tasks.expiration import _pending_prune_stmt, _run_pending_prune_reconcile
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._prune_marker_snapshot import SQL_NULL, foreign_marker_violations

_PG = pg_live_target()
PG_DSN = _PG.dsn

_CONNECT_ARGS = {"server_settings": {"search_path": "reservations"}}

_MIGRATION_PATH = (
    Path(__file__).resolve().parent.parent
    / "migrations"
    / "versions"
    / "0018_pending_fork_prune_sql_null.py"
)
_spec = importlib.util.spec_from_file_location("pending_fork_prune_sql_null", _MIGRATION_PATH)
_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_migration)

# Migration 0018's own Postgres predicate: no jsonb conversion, so a row such as
# `["\u0000"]` cannot make the snapshot query fail.
_EMPTY_FORMS_SQL = (
    "pending_fork_prune_device_ids IS NOT NULL AND"
    " CASE json_typeof(pending_fork_prune_device_ids)"
    " WHEN 'null' THEN true"
    " WHEN 'array' THEN json_array_length(pending_fork_prune_device_ids) = 0"
    " ELSE false END"
)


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


async def _markers(conn, user_id: uuid.UUID, *, own: bool) -> dict[uuid.UUID, str]:
    """Every row's marker as stored: SQL_NULL, or the raw JSON text."""
    op = "=" if own else "<>"
    rows = await conn.execute(
        text(
            "SELECT id, pending_fork_prune_device_ids IS NULL AS is_null,"
            " pending_fork_prune_device_ids::text AS raw"
            f" FROM reservations WHERE user_id {op} :u"
        ),
        {"u": user_id},
    )
    return {r.id: SQL_NULL if r.is_null else r.raw for r in rows}


async def _empty_form_ids(conn, user_id: uuid.UUID) -> set[uuid.UUID]:
    rows = await conn.execute(
        text(f"SELECT id FROM reservations WHERE user_id <> :u AND {_EMPTY_FORMS_SQL}"),
        {"u": user_id},
    )
    return {r.id for r in rows}


async def _committed_foreign(pg_engine, user_id: uuid.UUID) -> dict[uuid.UUID, str]:
    async with pg_engine.connect() as conn:
        return await _markers(conn, user_id, own=False)


async def _assert_committed_foreign_as_expected(pg_engine, user_id, before) -> None:
    after = await _committed_foreign(pg_engine, user_id)
    assert foreign_marker_violations(before, after) == []


async def _selected_own(conn, own_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """The reconciler's real statement, narrowed to this test's rows (its WHERE is
    ANDed with the id filter before the LIMIT applies)."""
    rows = await conn.execute(_pending_prune_stmt().where(Reservation.id.in_(own_ids)))
    return {r.id for r in rows}


def _reservation(user_id: uuid.UUID, **marker) -> Reservation:
    now = datetime.now(timezone.utc)
    return Reservation(
        id=uuid.uuid4(),
        user_id=user_id,
        device_ids=[],
        topology_type=TopologyType.PHYSICAL,
        purpose="live pg prune marker",
        start_time=now - timedelta(hours=1),
        end_time=now + timedelta(hours=2),
        status=ReservationStatus.ACTIVE,
        **marker,
    )


async def _insert_raw(conn, user_id: uuid.UUID, stored: str | None, status: str = "ACTIVE"):
    rid = uuid.uuid4()
    now = datetime.now(timezone.utc)
    await conn.execute(
        text(
            "INSERT INTO reservations (id, user_id, topology_type, start_time,"
            " end_time, status, pending_fork_prune_device_ids) VALUES"
            " (:id, :u, 'PHYSICAL', :s, :e, CAST(:st AS reservationstatus),"
            " CAST(:m AS json))"
        ),
        {
            "id": rid,
            "u": user_id,
            "s": now - timedelta(hours=1),
            "e": now + timedelta(hours=2),
            "st": status,
            "m": stored,
        },
    )
    return rid


def _joined_factory(conn):
    return async_sessionmaker(
        bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )


async def test_every_orm_emptying_write_stores_sql_null_on_postgres(pg_engine):
    user_id = uuid.uuid4()
    committed_before = await _committed_foreign(pg_engine, user_id)
    a, b, c = (str(uuid.uuid4()) for _ in range(3))

    async with pg_engine.connect() as conn:
        await conn.execution_options(isolation_level="REPEATABLE READ")
        trans = await conn.begin()
        try:
            foreign_before = await _markers(conn, user_id, own=False)
            factory = _joined_factory(conn)
            omitted = _reservation(user_id)
            explicit_none = _reservation(user_id, pending_fork_prune_device_ids=None)
            one_clear = _reservation(user_id, pending_fork_prune_device_ids=[a])
            two_clears = _reservation(user_id, pending_fork_prune_device_ids=[b, c])
            async with factory() as s:
                s.add_all([omitted, explicit_none, one_clear, two_clears])
                await s.commit()
            own = [omitted.id, explicit_none.id, one_clear.id, two_clears.id]

            with patch("app.services.reservation_service.AsyncSessionLocal", new=factory):
                await _clear_pending_fork_prune(one_clear.id, [a])
                await _clear_pending_fork_prune(two_clears.id, [b])
                partial = await _markers(conn, user_id, own=True)
                partial_selected = await _selected_own(conn, own)
                await _clear_pending_fork_prune(two_clears.id, [c])

            assert partial[two_clears.id].replace(" ", "") == f'["{c}"]'
            assert partial_selected == {two_clears.id}
            assert await _markers(conn, user_id, own=True) == dict.fromkeys(own, SQL_NULL)
            assert await _selected_own(conn, own) == set()
            assert await _markers(conn, user_id, own=False) == foreign_before
        finally:
            await trans.rollback()

    async with pg_engine.connect() as conn:
        assert await _markers(conn, user_id, own=True) == {}
    await _assert_committed_foreign_as_expected(pg_engine, user_id, committed_before)


async def test_the_heal_stores_sql_null_for_json_null_and_a_corrupt_marker_on_postgres(
    pg_engine,
):
    """JSON "null" loads as None: an attribute assignment of None would be no change
    and write nothing, so this is the case that proves the heal's Core UPDATE."""
    user_id = uuid.uuid4()
    committed_before = await _committed_foreign(pg_engine, user_id)
    real = f'["{uuid.uuid4()}"]'

    async with pg_engine.connect() as conn:
        await conn.execution_options(isolation_level="REPEATABLE READ")
        trans = await conn.begin()
        try:
            foreign_before = await _markers(conn, user_id, own=False)
            json_null = await _insert_raw(conn, user_id, "null")
            terminal_null = await _insert_raw(conn, user_id, "null", status="COMPLETED")
            corrupt = await _insert_raw(conn, user_id, "5")
            listed = await _insert_raw(conn, user_id, real)
            own = [json_null, terminal_null, corrupt, listed]
            assert await _selected_own(conn, own) == set(own)

            with patch(
                "app.services.reservation_service.AsyncSessionLocal", new=_joined_factory(conn)
            ):
                healed = [await _heal_non_actionable_prune_marker(rid) for rid in own]

            assert healed == [True, True, True, False]
            assert await _markers(conn, user_id, own=True) == {
                json_null: SQL_NULL,
                terminal_null: SQL_NULL,
                corrupt: SQL_NULL,
                listed: real,
            }
            assert await _selected_own(conn, own) == {listed}
            assert await _markers(conn, user_id, own=False) == foreign_before
        finally:
            await trans.rollback()

    async with pg_engine.connect() as conn:
        assert await _markers(conn, user_id, own=True) == {}
    await _assert_committed_foreign_as_expected(pg_engine, user_id, committed_before)


# SQLSTATE lock_not_available: what a statement gets when lock_timeout expires.
_LOCK_NOT_AVAILABLE = "55P03"


def _sqlstate(exc: DBAPIError) -> str | None:
    orig = exc.orig
    return getattr(orig, "sqlstate", None) or getattr(orig.__cause__, "sqlstate", None)


async def _write_while_the_heal_holds_the_row(rid: uuid.UUID, marker: str) -> dict:
    """The concurrent writer: on its own engine (it runs on another thread's event
    loop), read the row's committed marker, then try to store a real list on it with
    a lock_timeout of one second. Returns what it saw and how the write ended."""
    engine = _make_engine()
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SET lock_timeout = '1s'"))
            # A plain SELECT takes no row lock, so it never waits on the heal's.
            row = (
                await conn.execute(
                    text(
                        "SELECT pending_fork_prune_device_ids IS NULL AS is_null,"
                        " pending_fork_prune_device_ids::text AS raw"
                        " FROM reservations WHERE id = :id"
                    ),
                    {"id": rid},
                )
            ).one()
            await conn.commit()
            seen = SQL_NULL if row.is_null else row.raw
            try:
                await conn.execute(
                    text(
                        "UPDATE reservations SET pending_fork_prune_device_ids ="
                        " CAST(:m AS json) WHERE id = :id"
                    ),
                    {"m": marker, "id": rid},
                )
                await conn.commit()
            except DBAPIError as exc:
                await conn.rollback()
                return {"seen": seen, "write": _sqlstate(exc) or repr(exc.orig)}
            return {"seen": seen, "write": "committed"}
    finally:
        await engine.dispose()


async def test_the_heal_holds_the_row_lock_from_its_re_read_to_its_update(pg_engine):
    """A real list written between the heal's re-read and its UPDATE must not be
    nulled. The heal re-reads the marker `FOR UPDATE`, so a concurrent writer cannot
    commit in that window: it waits for the heal's commit. Without the lock the
    writer commits a real list and the heal's `IS NOT NULL` UPDATE (READ COMMITTED
    re-checks the new row version) stores SQL NULL over it, which is issue #462 again.
    `test_pending_fork_prune.py`'s
    `test_a_real_marker_written_between_the_select_and_the_heal_survives` commits its
    write before the heal starts, so the re-read alone passes it; this test needs a
    real second connection.

    Isolation. Unlike the rest of this suite, the heal must commit and the writer
    must run on its own connection, so the test COMMITS one row of its own: a
    COMPLETED reservation under a random id and user_id holding JSON "null", seeded
    with raw SQL, deleted in a `finally`. It touches no other row, and the committed
    foreign markers are compared after it exactly as in the other tests.

    Ordering, without sleeps. `_prune_marker_actionable` runs exactly once in the heal,
    after the `FOR UPDATE` re-read and before the UPDATE; the patched one runs the
    writer there, on a second engine on another thread's event loop (the heal's own
    loop is blocked meanwhile, so its transaction cannot commit and the lock is
    certainly held while the writer waits). The writer's `lock_timeout` of one second
    bounds that wait; it never orders anything.

    Beside the gate's running sweeper. That sweeper heals a JSON "null" in any status,
    so it may store SQL NULL on this row before this heal reads it. The lock does not
    depend on the value: `FOR UPDATE` locks the row whether its marker is JSON "null"
    or SQL NULL, the predicate is called either way, and the writer is refused either
    way; so the lock assertion holds in both cases and the mutant fails in both (its
    writer commits, and the heal's UPDATE then matches the real list). The writer
    records the committed marker the heal locked, and the heal must return True
    exactly when that was JSON "null". COMPLETED keeps every other sweep step off the
    row (the reminder, expiry, and fork backstop select ACTIVE rows; the fork archive
    only acts on ids cabling reports; nothing requests a purpose classification).
    """
    user_id = uuid.uuid4()
    committed_before = await _committed_foreign(pg_engine, user_id)
    real = f'["{uuid.uuid4()}"]'
    async with pg_engine.connect() as conn:
        rid = await _insert_raw(conn, user_id, "null", status="COMPLETED")
        await conn.commit()

    outcome: dict = {}

    def _actionable_then_concurrent_write(marker: object) -> bool:
        actionable = _prune_marker_actionable(marker)
        if not outcome:
            try:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    outcome.update(
                        pool.submit(
                            asyncio.run, _write_while_the_heal_holds_the_row(rid, real)
                        ).result()
                    )
            except BaseException as exc:  # surfaced by the assertions below
                outcome["error"] = repr(exc)
        return actionable

    try:
        with (
            patch(
                "app.services.reservation_service.AsyncSessionLocal",
                new=async_sessionmaker(pg_engine, expire_on_commit=False),
            ),
            patch(
                "app.services.reservation_service._prune_marker_actionable",
                new=_actionable_then_concurrent_write,
            ),
        ):
            healed = await _heal_non_actionable_prune_marker(rid)
        async with pg_engine.connect() as conn:
            after = (await _markers(conn, user_id, own=True))[rid]
    finally:
        async with pg_engine.connect() as conn:
            await conn.execute(text("DELETE FROM reservations WHERE id = :id"), {"id": rid})
            await conn.commit()

    assert "error" not in outcome, outcome
    assert outcome["write"] == _LOCK_NOT_AVAILABLE, (
        f"the concurrent write was not refused while the heal held the row: it ended "
        f"{outcome['write']!r}, and after the heal the marker is {after!r} (a real "
        f"list, {real}, was written between the heal's re-read and its UPDATE)"
    )
    assert outcome["seen"] in ("null", SQL_NULL)
    assert healed is (outcome["seen"] == "null")
    assert after == SQL_NULL
    async with pg_engine.connect() as conn:
        assert await _markers(conn, user_id, own=True) == {}
    await _assert_committed_foreign_as_expected(pg_engine, user_id, committed_before)


# (stored json text, or None for SQL NULL; expected state after the upgrade)
_MIGRATION_ROWS = [
    ("null", SQL_NULL),
    (" null ", SQL_NULL),
    ("[]", SQL_NULL),
    ("[ ]", SQL_NULL),
    (None, SQL_NULL),
    ('["2d1f6c1e-0d7c-4b5e-9a51-0f3c1b2a4d5e"]', '["2d1f6c1e-0d7c-4b5e-9a51-0f3c1b2a4d5e"]'),
    ('["a",  "b"]', '["a",  "b"]'),
    # Postgres `json` stores this; a `::jsonb` cast refuses it, which would abort the
    # whole upgrade.
    ('["\\u0000"]', '["\\u0000"]'),
    # Corrupt non-list shapes are left to the reconciler's heal.
    ("{}", "{}"),
    ('""', '""'),
    ("5", "5"),
    ("true", "true"),
]


def _upgrade(sync_conn) -> None:
    with Operations.context(MigrationContext.configure(sync_conn)):
        _migration.upgrade()


async def test_migration_0018_rewrites_empty_markers_to_sql_null_on_postgres(
    pg_engine, monkeypatch
):
    # Qualified the way the stack runs it (DB_SCHEMA=reservations).
    monkeypatch.setattr(_migration, "_schema", "reservations")
    user_id = uuid.uuid4()
    committed_before = await _committed_foreign(pg_engine, user_id)

    async with pg_engine.connect() as conn:
        await conn.execution_options(isolation_level="REPEATABLE READ")
        trans = await conn.begin()
        try:
            foreign_before = await _markers(conn, user_id, own=False)
            foreign_empty = await _empty_form_ids(conn, user_id)
            expected: dict[uuid.UUID, str] = {}
            for stored, after in _MIGRATION_ROWS:
                expected[await _insert_raw(conn, user_id, stored)] = after
            before = await _markers(conn, user_id, own=True)
            assert sorted(before.values()) == sorted(
                SQL_NULL if stored is None else stored for stored, _ in _MIGRATION_ROWS
            )

            await conn.run_sync(_upgrade)
            assert await _markers(conn, user_id, own=True) == expected
            foreign_expected = {
                rid: SQL_NULL if rid in foreign_empty else marker
                for rid, marker in foreign_before.items()
            }
            assert await _markers(conn, user_id, own=False) == foreign_expected

            await conn.run_sync(_upgrade)
            assert await _markers(conn, user_id, own=True) == expected
            assert await _markers(conn, user_id, own=False) == foreign_expected
        finally:
            await trans.rollback()

    async with pg_engine.connect() as conn:
        assert await _markers(conn, user_id, own=True) == {}
    await _assert_committed_foreign_as_expected(pg_engine, user_id, committed_before)


# --- The rotation by attempt time (issue #1528) ----------------------------------------


async def _insert_rotation_row(
    conn,
    user_id: uuid.UUID,
    *,
    updated_at: datetime,
    attempted_at: datetime | None = None,
    marker: str | None = None,
    status: str = "ACTIVE",
    start_offset: timedelta = timedelta(hours=-1),
    rid: uuid.UUID | None = None,
) -> uuid.UUID:
    rid = rid or uuid.uuid4()
    now = datetime.now(timezone.utc)
    await conn.execute(
        text(
            "INSERT INTO reservations (id, user_id, topology_type, start_time, end_time,"
            " status, pending_fork_prune_device_ids, pending_fork_prune_attempted_at,"
            " updated_at) VALUES (:id, :u, 'PHYSICAL', :s, :e,"
            " CAST(:st AS reservationstatus), CAST(:m AS json), :a, :ua)"
        ),
        {
            "id": rid,
            "u": user_id,
            "s": now + start_offset,
            "e": now + start_offset + timedelta(hours=3),
            "st": status,
            "m": marker,
            "a": attempted_at,
            "ua": updated_at,
        },
    )
    return rid


async def _rotation_state(conn, user_id: uuid.UUID, *, own: bool) -> dict:
    """Each row's (status, marker as SQL_NULL or raw text, attempt stamp, updated_at):
    the rows of `user_id` when `own`, every other row otherwise."""
    op = "=" if own else "<>"
    rows = await conn.execute(
        text(
            "SELECT id, status::text AS status, pending_fork_prune_device_ids IS NULL AS"
            " is_null, pending_fork_prune_device_ids::text AS raw,"
            " pending_fork_prune_attempted_at AS attempted_at, updated_at"
            f" FROM reservations WHERE user_id {op} :u"
        ),
        {"u": user_id},
    )
    return {
        r.id: (r.status, SQL_NULL if r.is_null else r.raw, r.attempted_at, r.updated_at)
        for r in rows
    }


def _cabling_by_reservation(ticks: list[list[uuid.UUID]], succeeds: set[uuid.UUID]):
    """Cabling's prune route, recording each call's reservation in the current tick:
    200 converged for `succeeds`, unreachable for every other reservation."""

    async def fork_call(method, path, json_body=None):
        rid = uuid.UUID(path.split("/")[3])
        ticks[-1].append(rid)
        if rid not in succeeds:
            raise RuntimeError("cabling down")
        resp = MagicMock()
        resp.status_code = 200
        resp.text = ""
        resp.json.return_value = {
            "fork_id": str(uuid.uuid4()),
            "version_number": 1,
            "changed": False,
            "released": [],
        }
        return resp

    return patch(
        "app.services.reservation_service._cabling_fork_call",
        new=AsyncMock(side_effect=fork_call),
    )


async def test_the_rotation_order_and_the_starvation_case_on_postgres(pg_engine, monkeypatch):
    """RES-FORK-17 on the real server (issue #1528). (1) The real statement's order over
    seeded rows: never-stamped first (Postgres puts NULLs LAST on ASC, so this fails
    without the explicit NULLS FIRST), then by stamp, a tie by updated_at, then by id.
    (2) #1528's case through the real reconciler: 20 rows whose prune fails every
    tick, all older than a 21st whose prune succeeds; the 21st is pruned on tick 2, and
    the stamps on the 20 leave their updated_at alone.

    Isolation: one rolled-back REPEATABLE READ transaction, the production sessions
    joined to it through savepoints. The reconciler's statement is narrowed to this
    test's rows (its WHERE ANDed with an id filter before the LIMIT), so it never
    selects a committed row of the database it runs in. Bystanders seeded in the same
    transaction under another random user id (a marked row outside the filter, an
    unmarked row, a terminal marked row) and every committed foreign row must come
    through exactly as they were: status, marker, stamp, and updated_at; a stamp keyed
    by anything wider than the id fails that. After the rollback the committed foreign
    markers are compared as in the rest of this suite."""
    monkeypatch.setattr(settings, "internal_api_token", "live-pg-token")
    user_id = uuid.uuid4()
    bystander_user = uuid.uuid4()
    committed_before = await _committed_foreign(pg_engine, user_id)
    t = datetime.now(timezone.utc) - timedelta(days=1)
    s0, s1 = t + timedelta(hours=2), t + timedelta(hours=3)

    def a_marker() -> str:
        return f'["{uuid.uuid4()}"]'

    async with pg_engine.connect() as conn:
        await conn.execution_options(isolation_level="REPEATABLE READ")
        trans = await conn.begin()
        try:
            foreign_before = await _rotation_state(conn, user_id, own=False)

            # (1) The order.
            never_new = await _insert_rotation_row(
                conn, user_id, updated_at=t + timedelta(hours=5), marker=a_marker()
            )
            never_old = await _insert_rotation_row(
                conn, user_id, updated_at=t + timedelta(hours=1), marker=a_marker()
            )
            earliest = await _insert_rotation_row(
                conn,
                user_id,
                updated_at=t + timedelta(hours=9),
                attempted_at=s0,
                marker=a_marker(),
            )
            tie_late = await _insert_rotation_row(
                conn, user_id, updated_at=t, attempted_at=s1, marker=a_marker()
            )
            # Inserted in descending id order, so an order without the id tie-break
            # returns them as inserted and fails.
            tie_both = sorted((uuid.uuid4() for _ in range(3)), reverse=True)
            for tied in tie_both:
                await _insert_rotation_row(
                    conn,
                    user_id,
                    updated_at=t - timedelta(hours=1),
                    attempted_at=s1,
                    marker=a_marker(),
                    rid=tied,
                )
            order_rows = [never_new, never_old, earliest, tie_late, *tie_both]
            ordered = await conn.execute(
                _pending_prune_stmt().where(Reservation.id.in_(order_rows))
            )
            assert [r.id for r in ordered] == [
                never_old,
                never_new,
                earliest,
                *sorted(tie_both),
                tie_late,
            ]
            await conn.execute(
                text("DELETE FROM reservations WHERE id = ANY(:ids)"), {"ids": order_rows}
            )

            # (2) The starvation case through the reconciler.
            stuck = [
                await _insert_rotation_row(
                    conn, user_id, updated_at=t + timedelta(seconds=i), marker=a_marker()
                )
                for i in range(20)
            ]
            newer = await _insert_rotation_row(
                conn, user_id, updated_at=t + timedelta(hours=12), marker=a_marker()
            )
            own = [*stuck, newer]
            long_before = t - timedelta(days=1)
            bystanders = {
                await _insert_rotation_row(
                    conn, bystander_user, updated_at=long_before, marker=a_marker()
                ),
                await _insert_rotation_row(conn, bystander_user, updated_at=long_before),
                await _insert_rotation_row(
                    conn,
                    bystander_user,
                    updated_at=long_before,
                    marker=a_marker(),
                    status="COMPLETED",
                ),
            }
            bystanders_before = await _rotation_state(conn, bystander_user, own=True)
            own_before = await _rotation_state(conn, user_id, own=True)

            factory = _joined_factory(conn)
            ticks: list[list[uuid.UUID]] = []
            with (
                patch("app.services.reservation_service.AsyncSessionLocal", new=factory),
                patch("app.tasks.expiration.AsyncSessionLocal", new=factory),
                patch(
                    "app.tasks.expiration._pending_prune_stmt",
                    new=lambda: _pending_prune_stmt().where(Reservation.id.in_(own)),
                ),
                _cabling_by_reservation(ticks, succeeds={newer}),
            ):
                for _ in range(2):
                    ticks.append([])
                    await _run_pending_prune_reconcile()

            assert ticks[0] == stuck
            assert ticks[1][0] == newer
            after = await _rotation_state(conn, user_id, own=True)
            assert after[newer][1] == SQL_NULL
            for rid in stuck:
                status, raw, attempted_at, updated_at = after[rid]
                assert (status, raw) == own_before[rid][:2]
                assert attempted_at is not None
                assert updated_at == own_before[rid][3], "the stamp moved updated_at"
            assert set(bystanders_before) == bystanders
            assert await _rotation_state(conn, bystander_user, own=True) == bystanders_before
            others_after = await _rotation_state(conn, user_id, own=False)
            assert others_after == {**foreign_before, **bystanders_before}
        finally:
            await trans.rollback()

    async with pg_engine.connect() as conn:
        assert await _markers(conn, user_id, own=True) == {}
        assert await _markers(conn, bystander_user, own=True) == {}
    await _assert_committed_foreign_as_expected(pg_engine, user_id, committed_before)


async def test_the_stamp_waits_for_a_concurrent_status_cas_and_keeps_what_it_wrote(pg_engine):
    """The stamp against a status compare-and-swap that holds the row (issue #1528): a
    second connection runs the real `_claim_status_transition` (PENDING to CANCELLED,
    which also moves updated_at) and holds its transaction open; the stamp, started
    then, must wait for that row lock (seen in pg_stat_activity, polled for at most ten
    seconds; nothing is ordered by a sleep) and, once the CAS commits, write only its
    column: the status stays CANCELLED and updated_at stays the CAS's. A stamp that
    wrote back anything it had read, or let the model's onupdate move updated_at,
    fails here.

    Isolation: the waiting stamp needs a committed row and two connections, so the test
    COMMITS one row of its own (a PENDING reservation under a random id and user_id,
    starting in a week, with no marker), writes no other row, and deletes it in a
    `finally`. No sweep step of a running service touches it: activation waits for its
    start, the reminder and the fork backstop select ACTIVE rows, the pending-prune
    reconciler selects marked rows, nothing requests a purpose classification, and the
    fork archive acts only on ids cabling reports."""
    user_id = uuid.uuid4()
    committed_before = await _committed_foreign(pg_engine, user_id)
    long_ago = datetime.now(timezone.utc) - timedelta(days=2)
    async with pg_engine.connect() as conn:
        rid = await _insert_rotation_row(
            conn, user_id, updated_at=long_ago, status="PENDING", start_offset=timedelta(days=7)
        )
        await conn.commit()

    stamp_at = datetime.now(timezone.utc).replace(microsecond=123456)
    waited = False
    try:
        async with pg_engine.connect() as cas_conn:
            cas_trans = await cas_conn.begin()
            cas_session = async_sessionmaker(bind=cas_conn, expire_on_commit=False)()
            assert await _claim_status_transition(
                cas_session,
                rid,
                (ReservationStatus.PENDING,),
                ReservationStatus.CANCELLED,
                ended_at=datetime.now(timezone.utc),
            )
            cas_updated_at = (
                await cas_conn.execute(
                    text("SELECT updated_at FROM reservations WHERE id = :id"), {"id": rid}
                )
            ).scalar_one()
            assert cas_updated_at != long_ago

            with patch(
                "app.services.reservation_service.AsyncSessionLocal",
                new=async_sessionmaker(pg_engine, expire_on_commit=False),
            ):
                stamp = asyncio.create_task(_stamp_pending_prune_attempt(rid, stamp_at))
                loop = asyncio.get_running_loop()
                deadline = loop.time() + 10
                async with pg_engine.connect() as watch:
                    while not waited and loop.time() < deadline:
                        waited = (
                            await watch.execute(
                                text(
                                    "SELECT count(*) FROM pg_stat_activity WHERE"
                                    " wait_event_type = 'Lock' AND query LIKE"
                                    " '%pending_fork_prune_attempted_at%'"
                                    " AND pid <> pg_backend_pid()"
                                )
                            )
                        ).scalar_one() == 1
                        await watch.rollback()
                        if not waited:
                            await asyncio.sleep(0.02)
                held = not stamp.done()
                await cas_trans.commit()
                await cas_session.close()
                wrote = await asyncio.wait_for(stamp, timeout=10)

        async with pg_engine.connect() as conn:
            final = (await _rotation_state(conn, user_id, own=True))[rid]
    finally:
        async with pg_engine.connect() as conn:
            await conn.execute(text("DELETE FROM reservations WHERE id = :id"), {"id": rid})
            await conn.commit()

    assert waited, "the stamp was never seen waiting on a lock"
    assert held, "the stamp finished while the CAS held the row"
    assert wrote is True
    status, marker, attempted_at, updated_at = final
    assert status == "CANCELLED"
    assert marker == SQL_NULL
    assert attempted_at == stamp_at
    assert updated_at == cas_updated_at
    async with pg_engine.connect() as conn:
        assert await _markers(conn, user_id, own=True) == {}
    await _assert_committed_foreign_as_expected(pg_engine, user_id, committed_before)
