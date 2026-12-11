"""Postgres-live proof of the activity ledger (issue #1944, RES-ACTIVITY-5, RES-ACTIVITY-7).

Against a real Postgres, at the chain's head, with rows the test does not own:

- Migration 0024 on a used database: inside one transaction the test seeds a
  reservation and ledger rows of its own, runs the downgrade (both tables and their rows
  are gone, every reservation row unchanged), the upgrade (both tables back, an empty
  ledger, one start row at the transaction's clock), and the pair again; then it rolls
  back, and on a new connection the database's own start row and ledger rows are as
  they were before.
- The write: the real upsert (`least`/`greatest` on conflict) from many concurrent
  sessions on one (reservation, device, hour) leaves one row holding the earliest and
  the latest event; a redelivery changes nothing; a reservation of another user on the
  same device and every foreign row are untouched.
- The read: the figures for one reservation on the real `timestamptz` and native
  status enum, and its ledger read served by the primary key with sequential scans off.
- The write's plans: on a dense ledger (3,000 reservations of their own, 30,000
  ledger rows, fresh statistics, the planner's settings untouched), the statements
  `record_activity` sends for one event, captured from the cursor and explained with
  their own parameters: the attribution read reaches `reservation_devices` and
  `reservations` through an index each (whichever the planner takes), the upsert reads
  no ledger row, and no plan holds a sequential scan.
- The report's plans at either end of a long history (issue #2014, OPS-REPORT-19): on
  100,000 reservations of their own from 1990 to 2081 (fresh statistics, the planner's
  settings untouched), the report's one ledger read reaches `reservations` through its
  `end_time` index for a window of the history's last 50 reservations and through its
  `start_time` index for its first 50, so removing either window bound on the
  reservations side fails it; rows near the real clock are in neither window.
- The cost (the issue's Load line): the consumer's per-event write (`handle_event`:
  the attribution read, one upsert, one commit) costs CPU time linear in the number of
  events, measured with the project's `growth_ratios` at 1,000 and 10,000 events and a
  bound of 20 for that tenfold step (linear work about 10, a quadratic part dominant at
  10,000 about 100). See that test's docstring for what the bound does and does not
  see; the server's side is what the two plan checks cover.

Env contract identical to test_reservation_status_cas_live_pg.py:
    HERD_TEST_PG_DSN        SQLAlchemy asyncpg DSN of the database to use. Unset or
                            empty, the suite is skipped and connects to nothing; a
                            named database that does not answer skips it too.
    HERD_TEST_PG_REQUIRED   "1" (or any value not in ("", "0")) turns either skip
                            into an error at setup (herd_common.pg_live_suite).

Gate-ledger scoping (issue #819): every row the write tests commit belongs to
reservations under a random user id and is deleted in a `finally` (the ledger rows go
with them by the foreign key); foreign rows are snapshotted before and compared after.
The migration test commits nothing. The engine pins search_path to the reservations
schema.
"""

from __future__ import annotations

import asyncio
import importlib.util
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.services.activity_consumer import handle_event
from app.services.activity_service import hour_bucket, record_activity, reservation_activity
from herd_common.activity import ActivityEvent, ActivityKind, build_activity_event
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_PG = pg_live_target()
PG_DSN = _PG.dsn

_CONNECT_ARGS = {"server_settings": {"search_path": "reservations"}}
_SERVICES = Path(__file__).resolve().parents[2]

_MIGRATION_PATH = _SERVICES / "reservations" / "migrations" / "versions" / "0024_activity_ledger.py"
_spec = importlib.util.spec_from_file_location("activity_ledger_0024", _MIGRATION_PATH)
_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_migration)

# The project's cost helper, loaded by its file path (each service's own `tests`
# package shadows common's), registered under the name its dataclasses look up.
_COST_PATH = _SERVICES / "common" / "tests" / "_cost.py"
if "herd_common_tests_cost" not in sys.modules:
    _cost_spec = importlib.util.spec_from_file_location("herd_common_tests_cost", _COST_PATH)
    _cost_module = importlib.util.module_from_spec(_cost_spec)
    sys.modules["herd_common_tests_cost"] = _cost_module
    _cost_spec.loader.exec_module(_cost_module)
growth_ratios = sys.modules["herd_common_tests_cost"].growth_ratios

UTC = timezone.utc


def _make_engine(**kwargs):
    return create_async_engine(PG_DSN, connect_args=_CONNECT_ARGS, **kwargs)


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


async def _tables(conn) -> set[str]:
    rows = await conn.execute(
        text(
            "SELECT table_name FROM information_schema.tables WHERE table_schema ="
            " 'reservations' AND table_name IN ('device_activity_hours',"
            " 'activity_ledger_start')"
        )
    )
    return {r[0] for r in rows}


async def _all(conn, query: str) -> list[tuple]:
    return sorted(tuple(r) for r in await conn.execute(text(query)))


def _run(step):
    def _sync(sync_conn) -> None:
        with Operations.context(MigrationContext.configure(sync_conn)):
            step()

    return _sync


_INDEX_SCANS = ("Index Scan ", "Index Only Scan ", "Bitmap Heap Scan ")


def _assert_index_access(plan: str, table: str) -> None:
    """Every scan node of `table` in `plan` reads through an index (an index, an
    index-only, or a bitmap heap scan), and there is at least one."""
    nodes = [
        line.strip().removeprefix("->").strip()
        for line in plan.splitlines()
        if re.search(rf"Scan\b.* on {table}\b", line)
    ]
    assert nodes, plan
    for node in nodes:
        assert node.startswith(_INDEX_SCANS), plan


async def test_migration_0024_on_a_used_database(pg_engine, monkeypatch):
    monkeypatch.setattr(_migration, "_schema", "reservations")
    user_id = uuid.uuid4()
    rid, device = uuid.uuid4(), uuid.uuid4()
    async with pg_engine.connect() as conn:
        before_start = await _all(conn, "SELECT id, started_at FROM activity_ledger_start")
        before_ledger = await _all(conn, "SELECT * FROM device_activity_hours")
        assert [row[0] for row in before_start] == [1]

    async with pg_engine.connect() as conn:
        trans = await conn.begin()
        try:
            await conn.execute(text("SET LOCAL lock_timeout = '5s'"))
            await conn.execute(
                text(
                    "INSERT INTO reservations (id, user_id, topology_type, start_time, end_time,"
                    " status, purpose_classify_attempts) VALUES (:id, :u, 'PHYSICAL', now(),"
                    " now() + interval '1 hour', 'ACTIVE', 0)"
                ),
                {"id": rid, "u": user_id},
            )
            await conn.execute(
                text("INSERT INTO reservation_devices (reservation_id, device_id) VALUES (:r, :d)"),
                {"r": rid, "d": device},
            )
            await conn.execute(
                text(
                    "INSERT INTO device_activity_hours VALUES (:r, :d,"
                    " date_trunc('hour', now()), now(), now())"
                ),
                {"r": rid, "d": device},
            )
            reservations = await _all(conn, "SELECT * FROM reservations")
            devices = await _all(conn, "SELECT * FROM reservation_devices")
            clock = (await conn.execute(text("SELECT now()"))).scalar_one()
            for _ in range(2):
                await conn.run_sync(_run(_migration.downgrade))
                assert await _tables(conn) == set()
                assert await _all(conn, "SELECT * FROM reservations") == reservations
                assert await _all(conn, "SELECT * FROM reservation_devices") == devices
                await conn.run_sync(_run(_migration.upgrade))
                assert await _tables(conn) == {"device_activity_hours", "activity_ledger_start"}
                assert await _all(conn, "SELECT * FROM device_activity_hours") == []
                assert await _all(conn, "SELECT id, started_at FROM activity_ledger_start") == [
                    (1, clock)
                ]
                assert await _all(conn, "SELECT * FROM reservations") == reservations
                # The one-row rule and the cascade, on the tables the chain built.
                with pytest.raises(Exception, match="ck_activity_ledger_start_one_row"):
                    async with conn.begin_nested():
                        await conn.execute(
                            text("INSERT INTO activity_ledger_start VALUES (2, now())")
                        )
                await conn.execute(
                    text(
                        "INSERT INTO device_activity_hours VALUES (:r, :d,"
                        " date_trunc('hour', now()), now(), now())"
                    ),
                    {"r": rid, "d": device},
                )
                await conn.execute(text("DELETE FROM reservations WHERE id = :r"), {"r": rid})
                assert await _all(conn, "SELECT * FROM device_activity_hours") == []
                await conn.execute(
                    text(
                        "INSERT INTO reservations (id, user_id, topology_type, start_time,"
                        " end_time, status, purpose_classify_attempts) VALUES (:id, :u,"
                        " 'PHYSICAL', now(), now() + interval '1 hour', 'ACTIVE', 0)"
                    ),
                    {"id": rid, "u": user_id},
                )
                await conn.execute(
                    text(
                        "INSERT INTO reservation_devices (reservation_id, device_id)"
                        " VALUES (:r, :d)"
                    ),
                    {"r": rid, "d": device},
                )
                reservations = await _all(conn, "SELECT * FROM reservations")
                devices = await _all(conn, "SELECT * FROM reservation_devices")
        finally:
            await trans.rollback()

    async with pg_engine.connect() as conn:
        assert await _all(conn, "SELECT id, started_at FROM activity_ledger_start") == before_start
        assert await _all(conn, "SELECT * FROM device_activity_hours") == before_ledger
        assert await _all(conn, f"SELECT id FROM reservations WHERE user_id = '{user_id}'") == []


async def _seed(session_factory, user_id, devices, start, end, status) -> uuid.UUID:
    rid = uuid.uuid4()
    async with session_factory() as s:
        s.add(
            Reservation(
                id=rid,
                user_id=user_id,
                owner_name="live",
                device_ids=devices,
                topology_type=TopologyType.PHYSICAL,
                purpose="activity live",
                start_time=start,
                end_time=end,
                status=status,
            )
        )
        await s.commit()
    return rid


async def _cleanup(session_factory, user_id) -> None:
    async with session_factory() as s:
        await s.execute(delete(Reservation).where(Reservation.user_id == user_id))
        await s.commit()


def _event(device, at, rid=None) -> ActivityEvent:
    return ActivityEvent(
        event_id=uuid.uuid4(),
        device_id=device,
        reservation_id=rid,
        kind=ActivityKind.RUN_USER,
        occurred_at=at,
    )


async def test_concurrent_upserts_of_one_hour_leave_one_row_and_touch_no_foreign_row(pg_engine):
    sessions = async_sessionmaker(pg_engine, expire_on_commit=False)
    user_id = uuid.uuid4()
    device = uuid.uuid4()
    # Starts after the ledger did (the migration ran before this test), so the whole
    # booked window is measured.
    start = datetime.now(UTC).replace(microsecond=0)
    hour = hour_bucket(start)
    async with pg_engine.connect() as conn:
        foreign = await _all(conn, "SELECT * FROM device_activity_hours")
    try:
        mine = await _seed(
            sessions, user_id, [device], start, start + timedelta(hours=2), ReservationStatus.ACTIVE
        )
        # Another reservation on the same device, after mine: never written by my events.
        theirs = await _seed(
            sessions,
            user_id,
            [device],
            start + timedelta(hours=2),
            start + timedelta(hours=4),
            ReservationStatus.COMPLETED,
        )
        seeded_at = start + timedelta(hours=3)
        async with sessions() as s:
            assert await record_activity(s, _event(device, seeded_at, theirs)) == [theirs]
            await s.commit()
        # Thirty instants in the reservation's first hour bucket, each sent twice at once
        # from its own session.
        times = [hour + timedelta(minutes=m, seconds=7) for m in range(0, 60, 2)]
        times = [t for t in times if t >= start] or [start]

        async def one(at):
            async with sessions() as s:
                written = await record_activity(s, _event(device, at, mine))
                await s.commit()
                return written

        results = await asyncio.gather(*(one(at) for at in times * 2))
        assert all(r == [mine] for r in results)
        async with pg_engine.connect() as conn:
            rows = await _all(
                conn,
                "SELECT reservation_id, device_id, hour_start, first_at, last_at FROM"
                f" device_activity_hours WHERE reservation_id IN ('{mine}', '{theirs}')",
            )
            others = await _all(
                conn,
                "SELECT * FROM device_activity_hours WHERE reservation_id NOT IN"
                f" ('{mine}', '{theirs}')",
            )
        assert sorted(rows) == sorted(
            [
                (mine, device, hour, min(times), max(times)),
                (theirs, device, hour_bucket(seeded_at), seeded_at, seeded_at),
            ]
        )
        assert others == foreign

        # The figures on the real columns: W = [start, start + 2h), so the hours that
        # meet it are the start's hour and the next two when the start is past the hour.
        async with sessions() as s:
            reservation = await s.get(Reservation, mine)
            since, figures = await reservation_activity(
                s, reservation, now=start + timedelta(days=1)
            )
        assert since is not None and since <= start
        expected_hours = 2 if start == hour else 3
        assert (figures.reserved_device_hours, figures.active_device_hours) == (
            expected_hours,
            1,
        )
        (device_figures,) = figures.devices
        assert device_figures.last_activity_at == max(times)
    finally:
        await _cleanup(sessions, user_id)


async def test_the_ledger_read_is_served_by_the_primary_key(pg_engine):
    """The primary key leads with `reservation_id`, so one reservation's rows are a
    range of it, and the read's statement, explained with sequential scans off, scans
    the ledger through an index, never the whole table. Which index the planner takes
    for a given row count is its choice; that one leads with the reservation is the
    catalog's."""
    rid = uuid.uuid4()
    async with pg_engine.connect() as conn:
        key = (
            await conn.execute(
                text(
                    "SELECT array_agg(a.attname ORDER BY k.ord) FROM pg_index i"
                    " JOIN pg_class c ON c.oid = i.indexrelid"
                    " CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord)"
                    " JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum"
                    " WHERE c.relname = 'device_activity_hours_pkey' AND i.indisprimary"
                )
            )
        ).scalar_one()
        assert key == ["reservation_id", "device_id", "hour_start"]
        await conn.rollback()
        trans = await conn.begin()
        try:
            await conn.execute(text("SET LOCAL enable_seqscan = off"))
            plan = "\n".join(
                r[0]
                for r in await conn.execute(
                    text(
                        "EXPLAIN SELECT device_id, count(*), max(last_at) FROM"
                        " device_activity_hours WHERE reservation_id = :r AND device_id ="
                        " ANY(:d) AND hour_start >= :a AND hour_start < :b GROUP BY device_id"
                    ),
                    {
                        "r": rid,
                        "d": [uuid.uuid4() for _ in range(50)],
                        "a": datetime(2026, 1, 1, tzinfo=UTC),
                        "b": datetime(2027, 1, 1, tzinfo=UTC),
                    },
                )
            )
        finally:
            await trans.rollback()
    assert "Index" in plan, plan
    assert "Seq Scan on device_activity_hours" not in plan, plan


# The dense data the write-path plan check seeds under its own user: one device per
# reservation, each reservation ten hours long, ten ledger rows each.
_DENSE_RESERVATIONS = 3000
_DENSE_HOURS = 10


async def test_the_write_is_served_by_indexes_on_a_dense_ledger(pg_engine):
    """The consumer's write path, as the code sends it, on a dense ledger: the
    statements `record_activity` executes for one event (with a reservation id, and
    without one) are captured from the cursor and explained with their own parameters,
    the planner's statistics fresh (ANALYZE) and its settings untouched. No plan holds
    a sequential scan of any table; the attribution read reaches `reservation_devices`
    and `reservations` through an index each, every scan node of either table an
    index, index-only, or bitmap scan, so it reads index ranges rather than either
    whole table; which index is the planner's choice (the device index or the primary
    key of `reservation_devices`), so no index name is pinned. The upsert reads no
    ledger row, its only index use being its arbiter, the primary key. Then the shape:
    exactly the attribution read and one upsert per event."""
    from sqlalchemy import event as sa_event

    sessions = async_sessionmaker(pg_engine, expire_on_commit=False)
    user_id = uuid.uuid4()
    base = datetime(2024, 1, 1, tzinfo=UTC)
    devices = [uuid.uuid4() for _ in range(_DENSE_RESERVATIONS)]
    rids = [uuid.uuid4() for _ in range(_DENSE_RESERVATIONS)]
    try:
        async with sessions() as s:
            s.add_all(
                Reservation(
                    id=rid,
                    user_id=user_id,
                    owner_name="live",
                    device_ids=[device],
                    topology_type=TopologyType.PHYSICAL,
                    purpose="activity live dense",
                    start_time=base + timedelta(hours=_DENSE_HOURS * i),
                    end_time=base + timedelta(hours=_DENSE_HOURS * (i + 1)),
                    status=ReservationStatus.COMPLETED,
                )
                for i, (rid, device) in enumerate(zip(rids, devices, strict=True))
            )
            await s.flush()
            await s.execute(
                text(
                    "INSERT INTO device_activity_hours (reservation_id, device_id,"
                    " hour_start, first_at, last_at) SELECT r.id, d.device_id, r.start_time"
                    " + g * interval '1 hour', r.start_time + g * interval '1 hour',"
                    " r.start_time + g * interval '1 hour' FROM reservations r JOIN"
                    " reservation_devices d ON d.reservation_id = r.id CROSS JOIN"
                    " generate_series(0, :last) g WHERE r.user_id = :u"
                ),
                {"u": user_id, "last": _DENSE_HOURS - 1},
            )
            await s.commit()
        async with pg_engine.connect() as conn:
            await conn.execute(
                text("ANALYZE reservations, reservation_devices, device_activity_hours")
            )
            await conn.commit()

        middle = _DENSE_RESERVATIONS // 2
        at = base + timedelta(hours=_DENSE_HOURS * middle + 3, minutes=30)
        sent: list[tuple[str, tuple]] = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            sent.append((statement, tuple(parameters)))

        plans: list[list[str]] = []
        for named in (rids[middle], None):
            sent.clear()
            sa_event.listen(pg_engine.sync_engine, "before_cursor_execute", capture)
            try:
                async with sessions() as s:
                    written = await record_activity(s, _event(devices[middle], at, named))
                    await s.rollback()
            finally:
                sa_event.remove(pg_engine.sync_engine, "before_cursor_execute", capture)
            assert written == [rids[middle]]
            event_plans = []
            async with pg_engine.connect() as conn:
                for statement, parameters in sent:
                    rows = await conn.exec_driver_sql(f"EXPLAIN {statement}", parameters)
                    event_plans.append("\n".join(r[0] for r in rows))
                await conn.rollback()
            for plan in event_plans:
                assert "Seq Scan" not in plan, plan
            plans.append(event_plans)
        for read, upsert in plans:
            # Each table is reached through an index; which one is the planner's call
            # (it takes `reservation_devices`' primary key when the event names the
            # reservation, and may take another index on a database holding other rows).
            for table in ("reservation_devices", "reservations"):
                _assert_index_access(read, table)
            assert "Insert on device_activity_hours" in upsert, upsert
            assert "Conflict Arbiter Indexes: device_activity_hours_pkey" in upsert, upsert
    finally:
        await _cleanup(sessions, user_id)


def test_the_per_event_write_costs_cpu_time_linear_in_the_events():
    """The issue's Load line: 1,000 then 10,000 events through `handle_event`.

    What the bound sees: CPU time of this test process (`time.process_time`) for the
    whole batch, that is the client's work per event (building and compiling the
    statements, asyncpg's encoding and decoding, the handler's own Python), so a
    client-side cost that grows with the number of events fails it. What it does not
    see: anything the Postgres server does (planning, index and heap access, writes,
    lock waits) and wall-clock time, so a server-side cost that grows with the ledger,
    a statement that scans it for example, passes it; the plan checks
    (`test_the_ledger_read_is_served_by_the_primary_key`,
    `test_the_write_is_served_by_indexes_on_a_dense_ledger`) cover that side, by plan
    shape and not by time."""
    user_id = uuid.uuid4()
    devices = [uuid.uuid4() for _ in range(50)]
    start = datetime(2025, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=365)

    async def _setup() -> uuid.UUID:
        engine = _make_engine(poolclass=NullPool)
        try:
            return await _seed(
                async_sessionmaker(engine, expire_on_commit=False),
                user_id,
                devices,
                start,
                end,
                ReservationStatus.COMPLETED,
            )
        finally:
            await engine.dispose()

    rid = asyncio.run(_setup())

    def make(n: int) -> list[dict]:
        return [
            {
                **build_activity_event(
                    device_id=devices[i % len(devices)],
                    reservation_id=rid if i % 2 else None,
                    kind="run_user",
                    occurred_at=start + timedelta(minutes=7 * i),
                ),
                "event_id": str(uuid.uuid4()),
            }
            for i in range(n)
        ]

    def run(events: list[dict]) -> None:
        async def _all_events() -> None:
            engine = _make_engine(pool_size=1, max_overflow=0)
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            try:
                for event in events:
                    await handle_event(event, sessions)
            finally:
                await engine.dispose()

        asyncio.run(_all_events())

    try:
        n, times, ratios = growth_ratios(
            make, run, bound=20, start=1000, factor=10, steps=1, repeats=2
        )
    finally:

        async def _teardown() -> None:
            engine = _make_engine(poolclass=NullPool)
            try:
                await _cleanup(async_sessionmaker(engine), user_id)
            finally:
                await engine.dispose()

        asyncio.run(_teardown())
    assert n == 1000
    assert max(ratios) <= 20, (times, ratios)


async def _seed_dense(sessions, user_id, base, *, status=ReservationStatus.COMPLETED):
    """_DENSE_RESERVATIONS reservations of `user_id`, back to back from `base`, each of
    one device and _DENSE_HOURS hours, with a ledger row in every hour."""
    rids = [uuid.uuid4() for _ in range(_DENSE_RESERVATIONS)]
    async with sessions() as s:
        s.add_all(
            Reservation(
                id=rid,
                user_id=user_id,
                owner_name="live",
                device_ids=[uuid.uuid4()],
                topology_type=TopologyType.PHYSICAL,
                purpose="activity live surfaces",
                start_time=base + timedelta(hours=_DENSE_HOURS * i),
                end_time=base + timedelta(hours=_DENSE_HOURS * (i + 1)),
                status=status,
            )
            for i, rid in enumerate(rids)
        )
        await s.flush()
        await s.execute(
            text(
                "INSERT INTO device_activity_hours (reservation_id, device_id,"
                " hour_start, first_at, last_at) SELECT r.id, d.device_id, r.start_time"
                " + g * interval '1 hour', r.start_time + g * interval '1 hour',"
                " r.start_time + g * interval '1 hour' FROM reservations r JOIN"
                " reservation_devices d ON d.reservation_id = r.id CROSS JOIN"
                " generate_series(0, :last) g WHERE r.user_id = :u"
            ),
            {"u": user_id, "last": _DENSE_HOURS - 1},
        )
        await s.commit()
    async with sessions() as s:
        await s.execute(text("ANALYZE reservations, reservation_devices, device_activity_hours"))
        await s.commit()
    return rids


async def _explain_ledger_reads(pg_engine, run, *, seqscan: bool = True) -> list[str]:
    """Run `run(session)`, capture every statement it sends that reads the ledger, and
    return each one's plan, explained with its own parameters; with `seqscan` false,
    explained with sequential scans off (`SET LOCAL enable_seqscan = off`), which shows
    whether an index can serve the statement whatever the table's size."""
    from sqlalchemy import event as sa_event

    sessions = async_sessionmaker(pg_engine, expire_on_commit=False)
    sent: list[tuple[str, tuple]] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "device_activity_hours" in statement:
            sent.append((statement, tuple(parameters)))

    sa_event.listen(pg_engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with sessions() as s:
            await run(s)
            await s.rollback()
    finally:
        sa_event.remove(pg_engine.sync_engine, "before_cursor_execute", capture)
    plans = []
    async with pg_engine.connect() as conn:
        if not seqscan:
            await conn.execute(text("SET LOCAL enable_seqscan = off"))
        for statement, parameters in sent:
            rows = await conn.exec_driver_sql(f"EXPLAIN {statement}", parameters)
            plans.append("\n".join(r[0] for r in rows))
        await conn.rollback()
    return plans


async def test_a_list_page_reads_the_ledger_once_by_the_primary_key(pg_engine):
    """Issue #1946, RES-ACTIVITY-11, on the dense ledger: the list's figures for a page
    of 50 reservations are ONE ledger read that the ledger's primary key (its leading
    column is the reservation) and `reservations`' primary key can serve, shown with
    sequential scans off: at 3,000 reservations and 30,000 ledger rows a sequential
    scan of either table is a fair choice for the planner, so which access it picks at
    this size is not pinned here; the plan at 100,000 reservations, with the planner's
    settings untouched, is pinned by
    `test_a_list_page_reads_reservations_and_the_ledger_by_primary_key_at_scale`. Each
    reservation's figures equal `reservation_activity`'s on the real `timestamptz`
    and status enum."""
    from app.services.activity_service import page_activity
    from sqlalchemy import select

    sessions = async_sessionmaker(pg_engine, expire_on_commit=False)
    user_id = uuid.uuid4()
    base = datetime(2024, 1, 1, tzinfo=UTC)
    now = base + timedelta(hours=_DENSE_HOURS * _DENSE_RESERVATIONS + 1)
    since = None
    try:
        await _seed_dense(sessions, user_id, base)
        async with sessions() as s:
            since = (await s.execute(text("SELECT started_at FROM activity_ledger_start"))).scalar()
            await s.execute(text("UPDATE activity_ledger_start SET started_at = :b"), {"b": base})
            page = (
                await s.scalars(
                    select(Reservation.id)
                    .where(Reservation.user_id == user_id)
                    .order_by(Reservation.start_time)
                    .offset(1000)
                    .limit(50)
                )
            ).all()
            await s.commit()

        async def _page(s):
            rows = [await s.get(Reservation, rid) for rid in page]
            return rows, await page_activity(s, rows, now=now)

        plans = await _explain_ledger_reads(pg_engine, _page, seqscan=False)
        assert len(plans) == 1, plans
        (plan,) = plans
        assert "Seq Scan" not in plan, plan
        assert "device_activity_hours_pkey" in plan, plan
        assert "reservations_pkey" in plan, plan
        async with sessions() as s:
            rows, (got_since, figures) = await _page(s)
            assert got_since == base
            assert len(rows) == 50
            for row in rows:
                _since, own = await reservation_activity(s, row, now=now)
                mine = figures[row.id]
                assert (mine.reserved_device_hours, mine.active_device_hours) == (
                    own.reserved_device_hours,
                    own.active_device_hours,
                )
                assert (mine.reserved_device_hours, mine.active_device_hours) == (
                    _DENSE_HOURS,
                    _DENSE_HOURS,
                )
    finally:
        async with sessions() as s:
            if since is not None:
                await s.execute(
                    text("UPDATE activity_ledger_start SET started_at = :b"), {"b": since}
                )
            await s.commit()
        await _cleanup(sessions, user_id)


async def test_the_report_reads_a_windows_ledger_once_by_the_hour_index(pg_engine):
    """Issue #1946, OPS-REPORT-19, on the dense ledger: the report's activity section
    reads the ledger in ONE statement, served by `ix_device_activity_hours_hour_start`
    over the window's hours, never a sequential scan of the ledger; and its user row
    equals a count straight from the table: every hour of the window that starts in
    `[start, end)`, here 50 whole reservations' hours."""
    from app.services.reporting_service import build_utilization_report

    sessions = async_sessionmaker(pg_engine, expire_on_commit=False)
    user_id = uuid.uuid4()
    base = datetime(2023, 1, 1, tzinfo=UTC)
    report_start = base + timedelta(hours=_DENSE_HOURS * 1500)
    report_end = report_start + timedelta(hours=_DENSE_HOURS * 50)
    now = base + timedelta(hours=_DENSE_HOURS * _DENSE_RESERVATIONS + 1)
    since = None
    try:
        await _seed_dense(sessions, user_id, base)
        async with sessions() as s:
            since = (await s.execute(text("SELECT started_at FROM activity_ledger_start"))).scalar()
            await s.execute(text("UPDATE activity_ledger_start SET started_at = :b"), {"b": base})
            await s.commit()

        async def _report(s):
            return await build_utilization_report(
                s,
                report_start,
                report_end,
                [ReservationStatus.COMPLETED],
                include_transit=False,
                now=now,
            )

        plans = await _explain_ledger_reads(pg_engine, _report)
        assert len(plans) == 1, plans
        (plan,) = plans
        assert "Seq Scan on device_activity_hours" not in plan, plan
        assert "ix_device_activity_hours_hour_start" in plan, plan
        async with sessions() as s:
            section = (await _report(s)).activity
            expected = (
                await s.execute(
                    text(
                        "SELECT count(*) FROM device_activity_hours h JOIN reservations r"
                        " ON r.id = h.reservation_id WHERE r.user_id = :u AND h.hour_start"
                        " >= :a AND h.hour_start < :b"
                    ),
                    {"u": user_id, "a": report_start, "b": report_end},
                )
            ).scalar()
        (row,) = [r for r in section.by_user if r.id == user_id]
        assert expected == _DENSE_HOURS * 50
        assert (row.active_device_hours, row.reserved_device_hours) == (expected, expected)
    finally:
        async with sessions() as s:
            if since is not None:
                await s.execute(
                    text("UPDATE activity_ledger_start SET started_at = :b"), {"b": since}
                )
            await s.commit()
        await _cleanup(sessions, user_id)


# The list's plan check at scale (issue #1946, RES-ACTIVITY-11): reservations of its
# own user, back to back, each of one device and _SCALE_HOURS hours, with a ledger row
# in every hour and one in the hour before the start.
_SCALE_RESERVATIONS = 100_000
_SCALE_HOURS = 2


async def test_a_list_page_reads_reservations_and_the_ledger_by_primary_key_at_scale(pg_engine):
    """Issue #1946, RES-ACTIVITY-11, on 100,000 reservations and 300,000 ledger rows
    of the test's own (fresh statistics, the planner's settings untouched): for a page
    of 1, 50, and 500 reservations as `list_user_reservations` chooses them, the list's
    figures are ONE ledger read whose plan holds no sequential scan of `reservations`
    or of the ledger, reaches `reservations` through its primary key and the ledger
    through its own. The page's ids bound both sides of the join, so the read does not
    grow with the table. The figures: each reservation's two booked hours, both
    active; the ledger row in the hour before the start is not counted, on the
    real `timestamptz` (RES-ACTIVITY-7)."""
    from app.services.activity_service import page_activity
    from app.services.reservation_service import list_user_reservations

    sessions = async_sessionmaker(pg_engine, expire_on_commit=False)
    user_id = uuid.uuid4()
    base = datetime(2021, 1, 1, tzinfo=UTC)
    now = base + timedelta(hours=_SCALE_HOURS * _SCALE_RESERVATIONS + 1)
    since = None
    try:
        async with sessions() as s:
            await s.execute(
                text(
                    "INSERT INTO reservations (id, user_id, owner_name, topology_type,"
                    " purpose, start_time, end_time, status, purpose_classify_attempts)"
                    " SELECT gen_random_uuid(), :u, 'live', 'PHYSICAL', 'activity live scale',"
                    " CAST(:b AS timestamptz) + g * :h * interval '1 hour',"
                    " CAST(:b AS timestamptz) + (g + 1) * :h * interval '1 hour', 'COMPLETED', 0"
                    " FROM generate_series(0, :n - 1) g"
                ),
                {"u": user_id, "b": base, "h": _SCALE_HOURS, "n": _SCALE_RESERVATIONS},
            )
            await s.execute(
                text(
                    "INSERT INTO reservation_devices (reservation_id, device_id)"
                    " SELECT id, gen_random_uuid() FROM reservations WHERE user_id = :u"
                ),
                {"u": user_id},
            )
            await s.execute(
                text(
                    "INSERT INTO device_activity_hours (reservation_id, device_id, hour_start,"
                    " first_at, last_at) SELECT r.id, d.device_id, r.start_time + g *"
                    " interval '1 hour', r.start_time + g * interval '1 hour', r.start_time +"
                    " g * interval '1 hour' FROM reservations r JOIN reservation_devices d ON"
                    " d.reservation_id = r.id CROSS JOIN generate_series(-1, :last) g"
                    " WHERE r.user_id = :u"
                ),
                {"u": user_id, "last": _SCALE_HOURS - 1},
            )
            since = (await s.execute(text("SELECT started_at FROM activity_ledger_start"))).scalar()
            await s.execute(text("UPDATE activity_ledger_start SET started_at = :b"), {"b": base})
            await s.commit()
        async with pg_engine.connect() as conn:
            await conn.execute(
                text("ANALYZE reservations, reservation_devices, device_activity_hours")
            )
            await conn.commit()

        results = {}
        for limit in (1, 50, 500):
            pages = []

            async def _page(s, limit=limit, pages=pages):
                rows, _total = await list_user_reservations(
                    s, user_id, skip=_SCALE_RESERVATIONS // 2, limit=limit, sort_by="start_time"
                )
                pages.append((rows, await page_activity(s, rows, now=now)))

            plans = await _explain_ledger_reads(pg_engine, _page)
            results[limit] = (plans, pages)
        # Every page size's plan first, then the figures.
        for limit, (plans, _pages) in results.items():
            assert len(plans) == 1, (limit, plans)
            (plan,) = plans
            assert "Seq Scan on reservations" not in plan, (limit, plan)
            assert "Seq Scan on device_activity_hours" not in plan, (limit, plan)
            assert "reservations_pkey" in plan, (limit, plan)
            assert "device_activity_hours_pkey" in plan, (limit, plan)
            _assert_index_access(plan, "reservations")
            _assert_index_access(plan, "device_activity_hours")
        for limit, (_plans, pages) in results.items():
            ((rows, (got_since, figures)),) = pages
            assert got_since == base
            assert len(rows) == limit
            assert {(f.reserved_device_hours, f.active_device_hours) for f in figures.values()} == {
                (_SCALE_HOURS, _SCALE_HOURS)
            }
    finally:
        async with sessions() as s:
            if since is not None:
                await s.execute(
                    text("UPDATE activity_ledger_start SET started_at = :b"), {"b": since}
                )
            await s.commit()
        await _cleanup(sessions, user_id)


# The report's plan check at either end of a long history (issue #2014, OPS-REPORT-19):
# reservations of the test's own user, one starting every _HISTORY_SPACING hours from
# 1990 to 2081, each of one device and _HISTORY_HOURS hours with a ledger row in every
# hour, so a database's own rows near the real clock, and the second user's rows the
# test seeds there, sit in the middle of the history, far from both report windows.
_HISTORY_RESERVATIONS = 100_000
_HISTORY_SPACING = 8
_HISTORY_HOURS = 2
_HISTORY_WINDOW = 50
_HISTORY_SECOND_USER_ROWS = 2_000


async def _index_on(conn, column: str) -> str:
    """The name of the one single-column btree index on `reservations.<column>`."""
    rows = await conn.execute(
        text(
            "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = current_schema()"
            " AND tablename = 'reservations'"
        )
    )
    names = [name for name, definition in rows if definition.endswith(f"USING btree ({column})")]
    assert len(names) == 1, (column, names)
    return names[0]


async def test_a_report_window_at_either_end_of_a_long_history_reaches_reservations_by_a_time_index(
    pg_engine,
):
    """Issue #2014, OPS-REPORT-19: the report's ledger read bounds its join on the
    reservations side by the window (`end_time` after the first counted hour,
    `start_time` before the first hour boundary at or after the last), and those two
    bounds change no figure, so only a plan can see them. On 100,000 reservations and
    200,000 ledger rows of the test's own, 2,000 reservations of a second user in the
    middle of the history, fresh statistics (ANALYZE), and the planner's settings
    untouched, the report's ONE ledger read for a window of the history's last 50
    reservations, ending at the request's clock, reaches `reservations` through its
    `end_time` index, and for a window of its first 50 through its `start_time` index;
    every scan node of `reservations` and of the ledger is an index access.

    What makes the choice stable: each window holds 50 of the 100,000 rows, so the
    bound on its side selects 0.05 percent of the table and the other bound almost all
    of it; with the bound, the cheapest plans start from the few rows the time index
    returns (a hash join estimated at 337 on the development host), and without it,
    the plan probes the primary key once per ledger row in the window (1,208), an
    index access too, which is why the time index's name is asserted. The ledger side
    may be either of its indexes: the hash join reads the window's hours through
    `ix_device_activity_hours_hour_start`, and a nested loop from the time index's rows
    reaches the ledger through `device_activity_hours_pkey` (a fair choice, close in
    cost, on a reused database), so no ledger index is named here;
    `test_the_report_reads_a_windows_ledger_once_by_the_hour_index` pins `hour_start`
    for a window in the middle of the history. Rows near the real clock (a used gate
    database's, and the second user's) are in neither bound's range. On a table of a
    few hundred rows the planner reads `reservations` whole whatever the bounds, so the
    seed's size is what the check needs.

    The figures: each window's user row equals a count straight from the table, two
    hours of each of its 50 reservations; the second user has no row; and every row of
    the database the test did not write, reservations and ledger, is unchanged."""
    from app.services.reporting_service import build_utilization_report

    sessions = async_sessionmaker(pg_engine, expire_on_commit=False)
    user_id, second_user = uuid.uuid4(), uuid.uuid4()
    base = datetime(1990, 1, 1, tzinfo=UTC)
    last_start = base + timedelta(hours=_HISTORY_SPACING * (_HISTORY_RESERVATIONS - 1))
    now = last_start + timedelta(hours=_HISTORY_HOURS + 1)
    windows = {
        "end_time": (
            base + timedelta(hours=_HISTORY_SPACING * (_HISTORY_RESERVATIONS - _HISTORY_WINDOW)),
            now,
        ),
        "start_time": (base, base + timedelta(hours=_HISTORY_SPACING * _HISTORY_WINDOW)),
    }
    others = (
        "SELECT r.id, r.status, r.start_time, r.end_time, r.ended_at, r.updated_at,"
        " h.device_id, h.hour_start, h.first_at, h.last_at FROM reservations r LEFT JOIN"
        " device_activity_hours h ON h.reservation_id = r.id WHERE r.user_id NOT IN (:u, :v)"
    )
    since = None
    try:
        async with sessions() as s:
            before = sorted(
                tuple(r) for r in await s.execute(text(others), {"u": user_id, "v": second_user})
            )
            await s.execute(
                text(
                    "INSERT INTO reservations (id, user_id, owner_name, topology_type,"
                    " purpose, start_time, end_time, status, purpose_classify_attempts)"
                    " SELECT gen_random_uuid(), :u, 'live', 'PHYSICAL', 'activity live history',"
                    " CAST(:b AS timestamptz) + g * :s * interval '1 hour',"
                    " CAST(:b AS timestamptz) + (g * :s + :h) * interval '1 hour', 'COMPLETED', 0"
                    " FROM generate_series(0, :n - 1) g"
                ),
                {
                    "u": user_id,
                    "b": base,
                    "s": _HISTORY_SPACING,
                    "h": _HISTORY_HOURS,
                    "n": _HISTORY_RESERVATIONS,
                },
            )
            await s.execute(
                text(
                    "INSERT INTO reservations (id, user_id, owner_name, topology_type,"
                    " purpose, start_time, end_time, status, purpose_classify_attempts)"
                    " SELECT gen_random_uuid(), :v, 'live', 'PHYSICAL', 'activity live history',"
                    " CAST(:c AS timestamptz) + g * interval '1 hour',"
                    " CAST(:c AS timestamptz) + (g + :h) * interval '1 hour', 'COMPLETED', 0"
                    " FROM generate_series(0, :n - 1) g"
                ),
                {
                    "v": second_user,
                    "c": datetime(2026, 1, 1, tzinfo=UTC),
                    "h": _HISTORY_HOURS,
                    "n": _HISTORY_SECOND_USER_ROWS,
                },
            )
            await s.execute(
                text(
                    "INSERT INTO reservation_devices (reservation_id, device_id)"
                    " SELECT id, gen_random_uuid() FROM reservations WHERE user_id IN (:u, :v)"
                ),
                {"u": user_id, "v": second_user},
            )
            await s.execute(
                text(
                    "INSERT INTO device_activity_hours (reservation_id, device_id, hour_start,"
                    " first_at, last_at) SELECT r.id, d.device_id, r.start_time + g *"
                    " interval '1 hour', r.start_time + g * interval '1 hour', r.start_time +"
                    " g * interval '1 hour' FROM reservations r JOIN reservation_devices d ON"
                    " d.reservation_id = r.id CROSS JOIN generate_series(0, :last) g"
                    " WHERE r.user_id IN (:u, :v)"
                ),
                {"u": user_id, "v": second_user, "last": _HISTORY_HOURS - 1},
            )
            since = (await s.execute(text("SELECT started_at FROM activity_ledger_start"))).scalar()
            await s.execute(text("UPDATE activity_ledger_start SET started_at = :b"), {"b": base})
            await s.commit()
        async with pg_engine.connect() as conn:
            await conn.execute(
                text("ANALYZE reservations, reservation_devices, device_activity_hours")
            )
            await conn.commit()
            indexes = {column: await _index_on(conn, column) for column in windows}

        results = {}
        for column, (report_start, report_end) in windows.items():

            async def _report(s, report_start=report_start, report_end=report_end):
                return await build_utilization_report(
                    s,
                    report_start,
                    report_end,
                    [ReservationStatus.COMPLETED],
                    include_transit=False,
                    now=now,
                )

            plans = await _explain_ledger_reads(pg_engine, _report)
            async with sessions() as s:
                section = (await _report(s)).activity
                expected = (
                    await s.execute(
                        text(
                            "SELECT count(*) FROM device_activity_hours h JOIN reservations r"
                            " ON r.id = h.reservation_id WHERE r.user_id = :u AND h.hour_start"
                            " >= :a AND h.hour_start < :b"
                        ),
                        {"u": user_id, "a": report_start, "b": report_end},
                    )
                ).scalar()
            results[column] = (plans, section, expected)
        # Both windows' plans first, then the figures.
        for column, (plans, _section, _expected) in results.items():
            assert len(plans) == 1, (column, plans)
            (plan,) = plans
            assert "Seq Scan" not in plan, (column, plan)
            _assert_index_access(plan, "reservations")
            _assert_index_access(plan, "device_activity_hours")
            assert indexes[column] in plan, (column, indexes[column], plan)
        for column, (_plans, section, expected) in results.items():
            assert expected == _HISTORY_HOURS * _HISTORY_WINDOW, column
            (row,) = [r for r in section.by_user if r.id == user_id]
            assert (row.active_device_hours, row.reserved_device_hours) == (expected, expected)
            assert not [r for r in section.by_user if r.id == second_user], column
        async with sessions() as s:
            after = sorted(
                tuple(r) for r in await s.execute(text(others), {"u": user_id, "v": second_user})
            )
        assert after == before
    finally:
        async with sessions() as s:
            if since is not None:
                await s.execute(
                    text("UPDATE activity_ledger_start SET started_at = :b"), {"b": since}
                )
            await s.commit()
        await _cleanup(sessions, user_id)
        await _cleanup(sessions, second_user)
