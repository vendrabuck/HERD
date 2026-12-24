"""Postgres-live proof of the key-based ledger writes of issues #2008 and #2009.

Issue #2008. Invariant: a key-based write to an L1, L2, or L3 ledger row changes the row
only when it is still in the status the write was decided on. Every key-based writer
(the failure writes `record_l1_failed`, `record_l2_failed`, `record_route_failed` with no
row id; the frozen parks of `record_l1_connect` and `record_route_active`; the releases
`release_l1_connection`, `release_l2_membership`, `release_route_membership`) reads its
row `FOR UPDATE` and holds the lock to its commit, so another writer of that row waits
for the commit and then acts on the row as written. Here:

  - each writer is stopped right after its locked read, a plain UPDATE of the same row
    is started from a second connection, and that UPDATE is seen waiting on the row lock
    in pg_stat_activity (by its own application_name) before the writer goes on;
  - the two interleavings of the issue run with the real writers: a build failure by key
    whose row a successful build flips ACTIVE (the flip waits, the failure lands first,
    the row ends ACTIVE with the winner's values), and a release failure by key whose row
    a successful removal releases (the release waits, then releases the failed row: the
    row ends RELEASED and the key holds no live row);
  - a build failure by key that finds an ACTIVE row writes nothing and ends its
    transaction: another connection takes the row `FOR UPDATE NOWAIT` while the writer's
    session is still open;
  - the other way round, each writer is the one that waits: another connection holds
    the row (an uncommitted UPDATE, or FOR SHARE), the writer is seen waiting in its
    read's FOR UPDATE tuple-lock mode in pg_locks, and once the holder commits it
    writes, parks, or releases that same row and inserts no second live row (a writer
    that took its row SKIP LOCKED or FOR SHARE fails this).

Issue #2009. Invariant: every read or key-based write that takes one row of an L1 or L2
key takes the same row on every run, by `KEY_ROW_ORDER` (the ACTIVE row, then the oldest
FAILED row, then the smaller id). The layouts of tests/test_wiring_ledger_key_rows.py run
on the real tables, where an unordered SELECT answers in whatever order the plan chooses:
the release gates, the failure writes by key, the L2 release by key (ORDER BY, LIMIT 1,
FOR UPDATE), and a build over two FAILED rows. Since #2029 the execution schema holds
each L1 and L2 key to one live row, so these layouts run below the guard, in a scratch
schema of their own whose one-live-row indexes are dropped (`below_the_guard`).

Issue #2026. Invariant: a successful L1 connect supersedes another reservation's row on
the pair (WIRE-LEDGER-11) only while that row is still ACTIVE, the state the connect read
it in. Here the row's own reservation holds it under its key-based writer's lock (a
failed disconnect by key, or a successful one), the connect reads the row ACTIVE and is
seen waiting on the row lock with its compare-and-swap, and once the holder commits the
connect leaves the row as that writer wrote it and records its own ACTIVE row.

The overlap is staged by events and a bounded poll, never by timing
(docs/specs/TESTING.md, issue #1473).

Used ledger (issue #819 and docs/specs/TESTING.md): this suite runs in the gate's
`_gate-pg-live-tests` phase against the gate's already-migrated, already-used execution
schema. Every test runs on random reservation, switch, and fabric ids, seeds FOREIGN rows
(another reservation's ACTIVE and FAILED rows on the same switch, and the same
reservation's on another switch, on every ledger it touches), snapshots every row of the
three ledgers it does not own before and after and asserts nothing changed, and deletes
its own and its seeded rows in a finally. Every FAILED row it writes carries at least
1,000,000 attempts, far above the default retry cap of 10, so the gate stack's own retry
tick does not select it.

Connections set search_path to the execution schema rather than flipping
`__table__.schema` (the reason is in test_wiring_retry_due_predicate_live_pg.py) and a
5 s lock_timeout, so a party that waits on a lock nobody releases fails in seconds.

Env contract identical to the other execution live-pg suites:
    HERD_TEST_PG_DSN        SQLAlchemy asyncpg DSN of the database to use. Unset or
                            empty, the suite is skipped and connects to nothing; a
                            named database that does not answer skips it too.
    HERD_TEST_PG_REQUIRED   "1" (or any value not in ("", "0")) turns either skip
                            into an error at setup (herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.route_assignment import RouteAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import l1_assignment_service as l1
from app.services import l2_membership_service as l2
from app.services import route_service as l3
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, or_, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._ledger_live_key_index import drop_live_key_indexes

_PG = pg_live_target()
PG_DSN = _PG.dsn


pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


EXECUTION_SCHEMA = "execution"
LOCK_TIMEOUT = "5s"
COORDINATION_TIMEOUT = 4
# Far above the default retry cap of 10: hides a FAILED row from the gate stack's tick.
HIDDEN_ATTEMPTS = 1_000_000
MODELS = {"l1": L1ConnectionAssignment, "l2": L2PortAssignment, "l3": RouteAssignment}
CA, CB = "1/1", "1/2"
PORT = "0/0/1"
ROUTES = [{"destination": "10.1.0.0/24", "next_hop": "192.0.2.1", "interface": "eth1"}]
WIN_ROUTES = [{"destination": "10.9.0.0/24", "next_hop": "192.0.2.9", "interface": "eth9"}]
FAILED_ROUTES = [{"destination": "10.5.0.0/24", "next_hop": "192.0.2.5", "interface": "eth5"}]
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
LATER = T0 + timedelta(minutes=1)


def _engine(application_name: str | None = None, schema: str = EXECUTION_SCHEMA):
    settings = {"search_path": schema, "lock_timeout": LOCK_TIMEOUT}
    if application_name is not None:
        settings["application_name"] = application_name
    return create_async_engine(PG_DSN, connect_args={"server_settings": settings})


@pytest.fixture
async def pg_engine():
    engine = _engine()
    await assert_connected_schema(engine, EXECUTION_SCHEMA)
    yield engine
    await engine.dispose()


@pytest.fixture
def session_factory(pg_engine):
    # expire_on_commit=False mirrors herd_common.database.make_database.
    return async_sessionmaker(pg_engine, expire_on_commit=False)


@pytest.fixture
async def tagged():
    """A session factory whose backend carries its own application_name, so a lock poll
    counts only that party. Disposed after the test."""
    engines: list = []

    def _make():
        name = f"herd-test-2008-{uuid.uuid4().hex[:10]}"
        engine = _engine(name)
        engines.append(engine)
        return async_sessionmaker(engine, expire_on_commit=False), name

    yield _make
    for engine in engines:
        await engine.dispose()


async def _seen_waiting(pg_engine, application_name: str, task: asyncio.Task) -> bool:
    """True once the party tagged `application_name` waits on a lock; False when its task
    finished without ever being seen waiting. Bounded below the lock timeout."""
    for _ in range(int(COORDINATION_TIMEOUT / 0.02)):
        async with pg_engine.connect() as conn:
            waiting = (
                await conn.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE wait_event_type = 'Lock' AND datname = current_database() "
                        "AND application_name = :app"
                    ),
                    {"app": application_name},
                )
            ).scalar_one()
        if waiting >= 1:
            return True
        if task.done():
            return False
        await asyncio.sleep(0.02)
    pytest.fail(f"{application_name} neither waited on a lock nor finished")


async def _row_lock_waited_for(pg_engine, application_name: str, table: str, task):
    """The modes of the row (tuple) locks the party tagged `application_name` holds while
    it waits on a lock, once it is seen so: a SELECT ... FOR UPDATE that meets a row
    another transaction holds takes the tuple lock in `AccessExclusiveLock` mode before
    it waits, a SELECT ... FOR SHARE in `RowShareLock` mode. None when its task finished
    without ever being seen waiting; the test fails when the party waits with no such
    lock until the bound, below the lock timeout. (The text of the waiting statement is
    not used: pg_stat_activity cuts it at track_activity_query_size, before the FOR
    UPDATE of a long SELECT.)"""
    for _ in range(int(COORDINATION_TIMEOUT / 0.02)):
        async with pg_engine.connect() as conn:
            modes = (
                (
                    await conn.execute(
                        text(
                            "SELECT l.mode FROM pg_stat_activity a "
                            "JOIN pg_locks l ON l.pid = a.pid "
                            "WHERE a.wait_event_type = 'Lock' "
                            "AND a.datname = current_database() "
                            "AND a.application_name = :app AND l.locktype = 'tuple' "
                            "AND l.relation = CAST(:tbl AS regclass)"
                        ),
                        {"app": application_name, "tbl": table},
                    )
                )
                .scalars()
                .all()
            )
        if modes:
            return sorted(modes)
        if task.done():
            return None
        await asyncio.sleep(0.02)
    pytest.fail(f"{application_name} neither waited on a row lock nor finished")


class _Ledger:
    """One test's key on one layer, its rows, and the foreign rows beside it."""

    def __init__(self, sf, layer: str):
        self.sf = sf
        self.layer = layer
        self.model = MODELS[layer]
        self.res, self.sw = uuid.uuid4(), uuid.uuid4()
        self.foreign_res, self.foreign_sw = uuid.uuid4(), uuid.uuid4()
        # A key holds one live row on every ledger (L3: issue #2007; L1 and L2: issue
        # #2029), so a FAILED foreign row goes on a key of its own, still another
        # reservation on the switch, or the reservation on another switch; the cleanup
        # reaches both through `res` and `sw`.
        self.third_res, self.third_sw = uuid.uuid4(), uuid.uuid4()
        # Reservations a test records a build of itself.
        self.connectors: list[uuid.UUID] = []
        self.va: uuid.UUID | None = None
        self.ids: dict[str, uuid.UUID] = {}
        low, high = sorted([uuid.uuid4(), uuid.uuid4()])
        self.row_ids = {"low": low, "high": high}

    async def allocation(self, res, vlan_id) -> uuid.UUID:
        async with self.sf() as s:
            va = VlanAssignment(
                reservation_id=res,
                fabric_id=uuid.uuid4(),
                vlan_id=vlan_id,
                switch_device_ids=[str(self.sw), str(self.foreign_sw)],
                defined_switch_ids=[str(self.sw), str(self.foreign_sw)],
                status="ACTIVE",
            )
            s.add(va)
            await s.commit()
            return va.id

    def _cols(self, res, sw, va) -> dict:
        if self.layer == "l1":
            pair = (CA, CB) if res == self.res else ("1/0", CB)
            return {
                "reservation_id": res,
                "switch_device_id": sw,
                "port_a": pair[0],
                "port_b": pair[1],
            }
        if self.layer == "l2":
            return {
                "reservation_id": res,
                "switch_device_id": sw,
                "port": PORT,
                "vlan_assignment_id": va,
            }
        return {"reservation_id": res, "device_id": sw, "routes": ROUTES}

    async def insert(
        self, res, sw, status, *, intended=None, last_error=None, at=None, id_=None, va=None
    ):
        async with self.sf() as s:
            row = self.model(
                id=id_ or uuid.uuid4(),
                status=status,
                intended=intended or ("RELEASED" if status == "RELEASED" else "ACTIVE"),
                attempts=HIDDEN_ATTEMPTS if status != "ACTIVE" else 0,
                last_error=last_error or ("seeded" if status != "ACTIVE" else None),
                **self._cols(res, sw, va or self.va),
            )
            if at is not None:
                row.created_at = at
            s.add(row)
            await s.commit()
            return row.id

    async def seed(self, layout, *, intended=None):
        if self.layer == "l2":
            self.va = await self.allocation(self.res, 100)
            foreign_va = await self.allocation(self.foreign_res, 200)
        for res, sw in ((self.foreign_res, self.sw), (self.res, self.foreign_sw)):
            for status in ("ACTIVE", "FAILED"):
                va = foreign_va if self.layer == "l2" and res == self.foreign_res else None
                if status == "FAILED":
                    res, sw = (
                        (self.third_res, sw) if res == self.foreign_res else (res, self.third_sw)
                    )
                await self.insert(res, sw, status, va=va)
        for name, status, at, which in layout:
            self.ids[name] = await self.insert(
                self.res,
                self.sw,
                status,
                intended=(intended or {}).get(name),
                at=at,
                id_=self.row_ids[which],
            )

    async def foreign_snapshot(self) -> dict:
        out = {}
        async with self.sf() as s:
            for model in MODELS.values():
                rows = (
                    (await s.execute(select(model).where(model.id.not_in(self.ids.values()))))
                    .scalars()
                    .all()
                )
                for r in rows:
                    out[(model.__tablename__, r.id)] = (
                        r.status,
                        r.intended,
                        r.attempts,
                        r.last_error,
                    )
        return out

    async def row(self, name: str) -> tuple:
        async with self.sf() as s:
            r = await s.get(self.model, self.ids[name])
            out = (r.status, r.intended, r.attempts, r.last_error)
            return out + ((r.routes,) if self.layer == "l3" else ())

    async def live_rows_of_key(self) -> list:
        key = (
            self.model.switch_device_id if self.layer != "l3" else self.model.device_id
        ) == self.sw
        async with self.sf() as s:
            return (
                (
                    await s.execute(
                        select(self.model.id).where(
                            self.model.reservation_id == self.res,
                            key,
                            self.model.status != "RELEASED",
                        )
                    )
                )
                .scalars()
                .all()
            )

    async def cleanup(self):
        reservations = [self.res, self.foreign_res, *self.connectors]
        switches = [self.sw, self.foreign_sw]
        async with self.sf() as s:
            for model in MODELS.values():
                sw_col = model.device_id if model is RouteAssignment else model.switch_device_id
                await s.execute(
                    delete(model).where(
                        or_(model.reservation_id.in_(reservations), sw_col.in_(switches))
                    )
                )
            await s.execute(
                delete(VlanAssignment).where(VlanAssignment.reservation_id.in_(reservations))
            )
            await s.execute(
                delete(ReservationWiringState).where(
                    ReservationWiringState.reservation_id.in_(reservations)
                )
            )
            await s.commit()


@pytest.fixture
async def ledgers(session_factory):
    """Make a test's ledgers; every one is cleaned up after the test."""
    made: list[_Ledger] = []

    def _make(layer):
        led = _Ledger(session_factory, layer)
        made.append(led)
        return led

    try:
        yield _make
    finally:
        for led in made:
            await led.cleanup()


@pytest.fixture
async def below_the_guard(pg_engine):
    """Issue #2029: the ledgers as they stood before it, for the #2009 layouts of two live
    rows of one key, which the one-live-row indexes refuse on the execution schema. A
    scratch schema of its own, created for the test and dropped after, whose ledger
    tables are built from the models and whose two one-live-row indexes are dropped
    (tests/_ledger_live_key_index.py); the ACTIVE-only indexes stay. Its `sf`, `ledgers`,
    and `tagged` stand in for the fixtures of those names; nothing is written to the
    execution schema but the scratch schema's CREATE and DROP."""
    name = f"ledger_order_{uuid.uuid4().hex[:12]}"
    async with pg_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{name}"'))
    engine = _engine(schema=name)
    engines = [engine]
    try:
        await assert_connected_schema(engine, name)
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda c: L1ConnectionAssignment.metadata.create_all(
                    c,
                    tables=[
                        model.__table__
                        for model in (*MODELS.values(), VlanAssignment, ReservationWiringState)
                    ],
                )
            )
        await drop_live_key_indexes(engine)
        sf = async_sessionmaker(engine, expire_on_commit=False)

        def tagged():
            app = f"herd-test-2009-{uuid.uuid4().hex[:10]}"
            tagged_engine = _engine(app, schema=name)
            engines.append(tagged_engine)
            return async_sessionmaker(tagged_engine, expire_on_commit=False), app

        yield SimpleNamespace(sf=sf, ledgers=lambda layer: _Ledger(sf, layer), tagged=tagged)
    finally:
        for made in engines:
            await made.dispose()
        async with pg_engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))


async def _freeze(led):
    async with led.sf() as s:
        await l1.freeze_reservation_wiring(s, led.res)


async def _fail_by_key(led, s, intended, attempts=3, err="driver failed"):
    if led.layer == "l1":
        return await l1.record_l1_failed(
            s, led.res, led.sw, CA, CB, attempts, err, intended=intended
        )
    if led.layer == "l2":
        return await l2.record_l2_failed(
            s, led.res, led.va, led.sw, PORT, attempts, err, intended=intended
        )
    return await l3.record_route_failed(
        s,
        led.res,
        led.sw,
        FAILED_ROUTES if intended == "ACTIVE" else None,
        attempts,
        err,
        intended=intended,
    )


async def _build(led, s):
    if led.layer == "l1":
        return await l1.record_l1_connect(s, led.res, led.sw, CA, CB)
    if led.layer == "l2":
        return await l2.record_l2_membership_active(s, led.res, led.va, led.sw, PORT)
    return await l3.record_route_active(s, led.res, led.sw, WIN_ROUTES)


async def _release(led, s):
    if led.layer == "l1":
        return await l1.release_l1_connection(s, led.res, led.sw, CA, CB)
    if led.layer == "l2":
        return await l2.release_l2_membership(s, led.res, led.sw, PORT)
    return await l3.release_route_membership(s, led.res, led.sw)


async def _run_held_after_locked_read(pg_engine, led, writer, other, tagged):
    """Run `writer` in its own session; right after its first SELECT ... FOR UPDATE of
    the ledger, start `other` on a tagged connection and wait until it is seen waiting on
    a lock (or has finished). Answer (writer's row, whether `other` waited)."""
    other_sf, name = tagged()
    seen: dict = {}

    async def _other():
        async with other_sf() as s2:
            return await other(led, s2)

    async with led.sf() as s:
        real_execute = s.execute

        async def _execute(statement, *args, **kwargs):
            result = await real_execute(statement, *args, **kwargs)
            lock = getattr(statement, "_for_update_arg", None)
            # Not the share lock on the wiring state, which a build's record takes first.
            if lock is not None and not lock.read and "task" not in seen:
                seen["task"] = asyncio.ensure_future(_other())
                seen["waited"] = await _seen_waiting(pg_engine, name, seen["task"])
            return result

        with patch.object(s, "execute", new=_execute):
            row = await writer(led, s)
    assert "task" in seen, "the writer never read its row FOR UPDATE"
    await asyncio.wait_for(seen["task"], COORDINATION_TIMEOUT * 2)
    return row, seen["waited"]


async def _probe_update(led, s):
    """Another writer of the row: one plain UPDATE of it by id, committed."""
    row_id = led.ids["meant"]
    await s.execute(update(led.model).where(led.model.id == row_id).values(last_error="probe"))
    await s.commit()


WRITERS = {
    "l3-failure-by-key": ("l3", "FAILED", False, lambda led, s: _fail_by_key(led, s, "RELEASED")),
    "l3-frozen-park": ("l3", "FAILED", True, _build),
    "l3-release-by-key": ("l3", "ACTIVE", False, _release),
    "l1-failure-by-key": ("l1", "FAILED", False, lambda led, s: _fail_by_key(led, s, "RELEASED")),
    "l1-frozen-park": ("l1", "FAILED", True, _build),
    "l1-release-by-key": ("l1", "ACTIVE", False, _release),
    "l2-failure-by-key": ("l2", "FAILED", False, lambda led, s: _fail_by_key(led, s, "RELEASED")),
    "l2-release-by-key": ("l2", "ACTIVE", False, _release),
}


@pytest.mark.parametrize(("layer", "status", "frozen", "writer"), WRITERS.values(), ids=WRITERS)
async def test_another_writer_of_the_row_waits_for_a_key_based_writers_commit(
    pg_engine, ledgers, tagged, layer, status, frozen, writer
):
    led = ledgers(layer)
    await led.seed([("meant", status, T0, "low")])
    if frozen:
        await _freeze(led)
    before = await led.foreign_snapshot()
    row, waited = await _run_held_after_locked_read(pg_engine, led, writer, _probe_update, tagged)
    assert waited, "the other writer's UPDATE did not wait on the row lock"
    assert row is not None and row.id == led.ids["meant"]
    # The writer's write landed first; the probe's, which waited, landed after it.
    assert (await led.row("meant"))[3] == "probe"
    assert await led.foreign_snapshot() == before


# What each key-based writer leaves on the row it took: (status, intended, last_error).
WRITTEN = {
    "l3-failure-by-key": ("FAILED", "RELEASED", "driver failed"),
    "l3-frozen-park": ("FAILED", "RELEASED", l3.FROZEN_PROVISION_PENDING_REMOVAL),
    "l3-release-by-key": ("RELEASED", "RELEASED", None),
    "l1-failure-by-key": ("FAILED", "RELEASED", "driver failed"),
    "l1-frozen-park": ("FAILED", "RELEASED", l1.FROZEN_BUILD_PENDING_RELEASE),
    "l1-release-by-key": ("RELEASED", "RELEASED", None),
    "l2-failure-by-key": ("FAILED", "RELEASED", "driver failed"),
    "l2-release-by-key": ("RELEASED", "RELEASED", None),
}


async def _hold_row(pg_engine, led, holder: str):
    """Another connection holds the key's row, uncommitted: an UPDATE of it (the row
    lock any writer of the row takes), or `SELECT ... FOR SHARE` (a lock that a writer
    taking its row FOR SHARE, or FOR KEY SHARE, would not wait on). Answers the open
    connection; the caller commits or rolls it back."""
    conn = await pg_engine.connect()
    await conn.begin()
    table = led.model.__table__.name
    if holder == "update":
        await conn.execute(
            text(f"UPDATE {table} SET last_error = 'holder' WHERE id = :id"),
            {"id": led.ids["meant"]},
        )
    else:
        await conn.execute(
            text(f"SELECT id FROM {table} WHERE id = :id FOR SHARE"), {"id": led.ids["meant"]}
        )
    return conn


@pytest.mark.parametrize("holder", ["update", "share"])
@pytest.mark.parametrize("writer_id", list(WRITERS))
async def test_a_key_based_writer_waits_for_a_row_another_connection_holds(
    pg_engine, ledgers, tagged, writer_id, holder
):
    """The key-based writer is the one that waits: another connection holds the key's
    one live row (an uncommitted UPDATE, or FOR SHARE), the writer starts on a tagged
    connection and is seen waiting on the row lock in FOR UPDATE mode (its read), the
    holder commits, and the writer then writes, parks, or releases that same row; no
    second live row is inserted for the key. A writer that skipped a locked row (SKIP
    LOCKED) would find no live row and insert one, or release nothing; one that took its
    row FOR SHARE would wait in `RowShareLock` mode, or pass its read beside the FOR
    SHARE holder and wait only in its write, holding no tuple lock."""
    layer, status, frozen, writer = WRITERS[writer_id]
    led = ledgers(layer)
    await led.seed([("meant", status, T0, "low")])
    if frozen:
        await _freeze(led)
    before = await led.foreign_snapshot()
    writer_sf, name = tagged()

    async def _write():
        async with writer_sf() as s:
            return await writer(led, s)

    conn = await _hold_row(pg_engine, led, holder)
    try:
        task = asyncio.ensure_future(_write())
        modes = await _row_lock_waited_for(pg_engine, name, led.model.__table__.name, task)
        await conn.commit()
    finally:
        await conn.close()
    row = await asyncio.wait_for(task, COORDINATION_TIMEOUT * 2)
    assert modes is not None, "the key-based writer did not wait on the held row"
    # FOR UPDATE, the mode of the writer's read; not an UPDATE's or a FOR SHARE's.
    assert modes == ["AccessExclusiveLock"]
    assert row is not None and row.id == led.ids["meant"]
    expected_status, expected_intended, expected_error = WRITTEN[writer_id]
    meant = await led.row("meant")
    assert (meant[0], meant[1], meant[3]) == (expected_status, expected_intended, expected_error)
    expected_live = [] if expected_status == "RELEASED" else [led.ids["meant"]]
    assert await led.live_rows_of_key() == expected_live
    assert await led.foreign_snapshot() == before


@pytest.mark.parametrize("layer", ["l1", "l2", "l3"])
async def test_a_build_racing_a_build_failure_by_key_waits_and_ends_active(
    pg_engine, ledgers, tagged, layer
):
    """Issue #2008, the flip: the failure reads the FAILED row, the successful build's
    compare-and-swap flip waits on its lock, the failure is written, and the flip then
    takes the row ACTIVE with its own values (L3: its routes). The failed pass's routes
    are then recorded on no row, one of the two windows #1481 tracks (WIRE-CLAIM-1)."""
    led = ledgers(layer)
    await led.seed([("meant", "FAILED", T0, "low")])
    before = await led.foreign_snapshot()
    row, waited = await _run_held_after_locked_read(
        pg_engine, led, lambda led, s: _fail_by_key(led, s, "ACTIVE"), _build, tagged
    )
    assert waited
    assert row.id == led.ids["meant"]
    expected = ("ACTIVE", "ACTIVE", HIDDEN_ATTEMPTS + 3, None)
    assert await led.row("meant") == expected + ((WIN_ROUTES,) if layer == "l3" else ())
    assert await led.live_rows_of_key() == [led.ids["meant"]]
    assert await led.foreign_snapshot() == before


@pytest.mark.parametrize("layer", ["l1", "l2", "l3"])
async def test_a_release_racing_a_release_failure_by_key_waits_and_ends_released(
    pg_engine, ledgers, tagged, layer
):
    """Issue #2008, the release: the failure reads the ACTIVE row, the successful
    removal's release waits on its lock, the failure is written, and the release then
    releases the row. The key ends with no live row."""
    led = ledgers(layer)
    await led.seed([("meant", "ACTIVE", T0, "low")])
    before = await led.foreign_snapshot()
    row, waited = await _run_held_after_locked_read(
        pg_engine, led, lambda led, s: _fail_by_key(led, s, "RELEASED"), _release, tagged
    )
    assert waited
    assert row.id == led.ids["meant"]
    assert (await led.row("meant"))[:2] == ("RELEASED", "RELEASED")
    assert await led.live_rows_of_key() == []
    assert await led.foreign_snapshot() == before


@pytest.mark.parametrize("layer", ["l1", "l2", "l3"])
async def test_a_build_failure_by_key_on_an_active_row_ends_its_transaction(
    ledgers, session_factory, layer
):
    """The build failure writes nothing on the ACTIVE row (WIRE-LEDGER-7) and commits, so
    the lock its read took is not held while its session stays open."""
    led = ledgers(layer)
    await led.seed([("meant", "ACTIVE", T0, "low")])
    before = await led.foreign_snapshot()
    async with session_factory() as s:
        row = await _fail_by_key(led, s, "ACTIVE")
        assert row.id == led.ids["meant"]
        async with session_factory() as other:
            taken = (
                await other.execute(
                    select(led.model.id)
                    .where(led.model.id == led.ids["meant"])
                    .with_for_update(nowait=True)
                )
            ).scalar_one()
            await other.rollback()
    assert taken == led.ids["meant"]
    assert (await led.row("meant"))[:4] == ("ACTIVE", "ACTIVE", 0, None)
    assert await led.foreign_snapshot() == before


# --- issue #2009: one order per ledger, on PostgreSQL ---------------------------------
#
# Since #2029 the execution schema holds each L1 and L2 key to one live row, so these
# layouts of two live rows run below the guard, in `below_the_guard`'s scratch schema.

ACTIVE_AND_FAILED = {
    "active-written-first": [("meant", "ACTIVE", T0, "low"), ("other", "FAILED", LATER, "high")],
    "failed-written-first-older-smaller-id": [
        ("other", "FAILED", T0, "low"),
        ("meant", "ACTIVE", LATER, "high"),
    ],
}
TWO_FAILED = {
    "older-written-second-larger-id": [
        ("other", "FAILED", LATER, "low"),
        ("meant", "FAILED", T0, "high"),
    ],
    "same-time-smaller-id-written-second": [
        ("other", "FAILED", T0, "high"),
        ("meant", "FAILED", T0, "low"),
    ],
}


def _layouts(*tables):
    merged: dict = {}
    for table in tables:
        merged |= table
    return pytest.mark.parametrize("layout", list(merged.values()), ids=list(merged))


def _meant_status(layout):
    return next(status for name, status, _at, _w in layout if name == "meant")


@pytest.mark.parametrize("layer", ["l1", "l2"])
@_layouts(ACTIVE_AND_FAILED, TWO_FAILED)
async def test_the_release_gate_and_a_release_failure_by_key_take_the_first_row(
    below_the_guard, layer, layout
):
    session_factory = below_the_guard.sf
    led = below_the_guard.ledgers(layer)
    meant_failed = _meant_status(layout) == "FAILED"
    await led.seed(layout, intended={"meant": "RELEASED"} if meant_failed else None)
    before = await led.foreign_snapshot()
    other = await led.row("other")
    async with session_factory() as s:
        if layer == "l1":
            assert await l1.pair_needs_release(s, led.res, led.sw, CB, CA) is True
        else:
            assert await l2.membership_needs_remove(s, led.res, led.sw, PORT) is True
    meant_attempts = (await led.row("meant"))[2]
    async with session_factory() as s:
        row = await _fail_by_key(led, s, "RELEASED")
    assert row.id == led.ids["meant"]
    assert (await led.row("meant"))[:4] == (
        "FAILED",
        "RELEASED",
        meant_attempts + 3,
        "driver failed",
    )
    assert await led.row("other") == other
    assert await led.foreign_snapshot() == before


@pytest.mark.parametrize("layer", ["l1", "l2"])
@_layouts(ACTIVE_AND_FAILED)
async def test_a_build_failure_by_key_changes_neither_row_of_a_key_with_an_active_row(
    below_the_guard, layer, layout
):
    session_factory = below_the_guard.sf
    led = below_the_guard.ledgers(layer)
    await led.seed(layout)
    before = await led.foreign_snapshot()
    rows = {name: await led.row(name) for name in ("meant", "other")}
    async with session_factory() as s:
        row = await _fail_by_key(led, s, "ACTIVE")
    assert row.id == led.ids["meant"]
    assert {name: await led.row(name) for name in ("meant", "other")} == rows
    assert await led.foreign_snapshot() == before


@pytest.mark.parametrize("layer", ["l1", "l2"])
@_layouts(ACTIVE_AND_FAILED, TWO_FAILED)
async def test_a_release_by_key_releases_the_first_row(below_the_guard, layer, layout):
    """release_l1_connection and release_l2_membership by key release the key's first row
    in KEY_ROW_ORDER (ORDER BY, LIMIT 1, FOR UPDATE) and leave the other live row as it
    is; on L1, before, the read took the key's one live row and raised
    MultipleResultsFound on such a key."""
    session_factory = below_the_guard.sf
    led = below_the_guard.ledgers(layer)
    await led.seed(layout)
    before = await led.foreign_snapshot()
    other = await led.row("other")
    async with session_factory() as s:
        if layer == "l1":
            row = await l1.release_l1_connection(s, led.res, led.sw, CB, CA)
        else:
            row = await l2.release_l2_membership(
                s, led.res, led.sw, PORT, expected_vlan_assignment_id=led.va
            )
    assert row is not None and row.id == led.ids["meant"]
    assert (await led.row("meant"))[:2] == ("RELEASED", "RELEASED")
    assert await led.row("other") == other
    assert await led.live_rows_of_key() == [led.ids["other"]]
    assert await led.foreign_snapshot() == before


@pytest.mark.parametrize("layer", ["l1", "l2"])
@_layouts(TWO_FAILED)
async def test_a_build_over_two_failed_rows_flips_the_oldest(below_the_guard, layer, layout):
    session_factory = below_the_guard.sf
    led = below_the_guard.ledgers(layer)
    await led.seed(layout)
    before = await led.foreign_snapshot()
    other = await led.row("other")
    async with session_factory() as s:
        row = await _build(led, s)
    assert row.id == led.ids["meant"]
    assert (await led.row("meant"))[:2] == ("ACTIVE", "ACTIVE")
    assert await led.row("other") == other
    assert await led.foreign_snapshot() == before


async def _probe_other(led, s):
    """A writer of the key's OTHER live row: one plain UPDATE of it by id, committed."""
    await s.execute(
        update(led.model).where(led.model.id == led.ids["other"]).values(last_error="probe")
    )
    await s.commit()


@pytest.mark.parametrize("layer", ["l1", "l2"])
@_layouts(ACTIVE_AND_FAILED)
async def test_a_failure_write_by_key_locks_only_the_row_it_takes(
    pg_engine, below_the_guard, layer, layout
):
    """The key's read takes one row (LIMIT 1 under the lock): a writer of the key's other
    live row does not wait on the failure write, so two writers of one key never hold
    each other's rows. Not run on L3, where the one-live-pin index refuses a second live
    pin of a key (issue #2007), so the key read meets one live pin. Since #2029 the same
    holds on L1 and L2, so the layouts are seeded below the guard (`below_the_guard`)."""
    tagged = below_the_guard.tagged
    led = below_the_guard.ledgers(layer)
    await led.seed(layout)
    before = await led.foreign_snapshot()
    row, waited = await _run_held_after_locked_read(
        pg_engine, led, lambda led, s: _fail_by_key(led, s, "RELEASED"), _probe_other, tagged
    )
    assert not waited
    assert row.id == led.ids["meant"]
    assert (await led.row("other"))[3] == "probe"
    assert await led.foreign_snapshot() == before


async def test_an_l1_failure_by_key_fills_only_an_unset_physical_connection(
    ledgers, session_factory
):
    """The L1 failure write's UPDATE fills `physical_connection_id` in the statement only
    while the row records none (a uuid bound into COALESCE on the real column)."""
    led = ledgers("l1")
    await led.seed([("meant", "FAILED", T0, "low")])
    before = await led.foreign_snapshot()
    first, second = uuid.uuid4(), uuid.uuid4()
    for phys in (first, second):
        async with session_factory() as s:
            await l1.record_l1_failed(
                s, led.res, led.sw, CA, CB, 1, "driver failed", phys, intended="RELEASED"
            )
    async with session_factory() as s:
        row = await s.get(L1ConnectionAssignment, led.ids["meant"])
    assert (row.physical_connection_id, row.attempts) == (first, HIDDEN_ATTEMPTS + 2)
    assert await led.foreign_snapshot() == before


# --- issue #2026: the L1 supersede changes only a row still ACTIVE ---


@pytest.mark.parametrize("move", ["failed_disconnect", "disconnect"])
async def test_a_connect_waits_on_a_moving_row_and_leaves_it_as_its_reservation_wrote_it(
    pg_engine, ledgers, tagged, move
):
    """The row's own reservation moves it (a failed disconnect by key writes it FAILED
    intended RELEASED, a successful disconnect writes it RELEASED with its own
    `released_at`) and is held right after its locked read. Another reservation's
    connect of the same pair then reads the row ACTIVE (the move is uncommitted) and is
    seen waiting on the row lock with its supersede; once the move commits, the
    supersede matches nothing, so the row keeps every value the move wrote, and the
    connect records its own ACTIVE row on the pair. Every foreign row is unchanged."""
    led = ledgers("l1")
    await led.seed([("meant", "ACTIVE", T0, "low")])
    before = await led.foreign_snapshot()
    connector = uuid.uuid4()
    led.connectors.append(connector)

    async def _move(led, s):
        if move == "failed_disconnect":
            return await _fail_by_key(led, s, "RELEASED")
        return await _release(led, s)

    async def _connect(led, s):
        return await l1.record_l1_connect(s, connector, led.sw, CB, CA)

    moved, waited = await _run_held_after_locked_read(pg_engine, led, _move, _connect, tagged)

    assert waited, "the connect never waited on the row the move held"
    async with led.sf() as s:
        row = await s.get(L1ConnectionAssignment, led.ids["meant"])
        if move == "failed_disconnect":
            assert (row.status, row.intended, row.attempts, row.last_error) == (
                "FAILED",
                "RELEASED",
                3,
                "driver failed",
            )
            assert row.released_at is None
        else:
            assert (row.status, row.intended) == ("RELEASED", "RELEASED")
            assert row.released_at == moved.released_at
        mine = (
            (
                await s.execute(
                    select(L1ConnectionAssignment).where(
                        L1ConnectionAssignment.reservation_id == connector
                    )
                )
            )
            .scalars()
            .all()
        )
    assert [(r.status, r.port_a, r.port_b, r.switch_device_id) for r in mine] == [
        ("ACTIVE", CA, CB, led.sw)
    ]
    after = await led.foreign_snapshot()
    assert {k: v for k, v in after.items() if k[1] != mine[0].id} == before
