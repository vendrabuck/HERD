"""Postgres-live proof of the one order a key's route pins are taken in (#1987).

Invariant: when one (reservation, switch) key holds more than one non-RELEASED route
pin, every reader and key-based writer in `route_service` takes the same pin of them,
by `KEY_PIN_ORDER`: the ACTIVE
pin, then the oldest FAILED pin by `created_at`, then the smallest `id`. Before issue
#1987 `get_effective_pinned_routes` ordered the string `status` descending, which put
FAILED first, and every other reader took whichever row the database returned first.

The SQLite tests in tests/test_route_ledger_predicates.py pin each function. Here the
same layouts run against the real `execution.route_assignments` table, where an
unordered SELECT answers in whatever order the plan chooses, `id` is a native uuid,
`created_at` a `timestamptz`, and `release_unapplied_route_pin` takes its row
`FOR UPDATE` after the ORDER BY. Each layout is written so that the order the rows were
inserted in, their creation times, and their ids, read alone, point at the other pin
in at least one case:

  - an ACTIVE and a FAILED pin, the ACTIVE one written first, and the FAILED one
    written first with the older time and the smaller id;
  - two FAILED pins, the older written second with the larger id, and two with the
    same time, the smaller id written second.

For each: `get_effective_pinned_routes`, `route_needs_remove`, and
`possibly_installed_routes` answer the meant pin; `record_route_failed` by key leaves
both pins of a key with an ACTIVE pin unchanged for a build failure and writes a
release failure on the meant pin; `release_route_membership` releases the meant pin by
key and exactly the named pin by `row_id`; `record_route_active` flips the oldest of two
FAILED pins; `release_unapplied_route_pin` releases the oldest of two empty FAILED pins.

Below the guard (issue #2007): since migration 0028 the execution schema holds each key
to one live pin (`uq_route_live_per_res_device`), so such a key can no longer be written
there, and the order is kept as it was for a key that would hold more. Each test
therefore runs in a scratch schema of its own, created for the test and dropped after,
whose `route_assignments` and `reservation_wiring_state` are built from the models and
whose one-live-pin index is swapped for the ACTIVE-only index it replaced
(`uq_route_active_per_res_device`, tests/_route_pin_index.py), the ledger as it stood
before #2007. In the gate's `_gate-pg-live-tests` phase it writes nothing to the
gate's execution schema (its only statements there are the scratch schema's CREATE and
DROP and the schema check). Every test still runs on random reservation and switch ids,
seeds FOREIGN pins (an ACTIVE and a FAILED pin of another reservation on the same
switch, and of the same reservation on another switch), snapshots every
`route_assignments` row it does not own before and after and asserts nothing changed,
and deletes its own and its seeded rows in a finally.

Connections set search_path to the scratch schema rather than flipping
`__table__.schema` (the reason is in test_wiring_retry_due_predicate_live_pg.py) and a
5 s lock_timeout, so a writer that waits on a lock nobody releases fails in seconds.

Env contract identical to the other execution live-pg suites:
    HERD_TEST_PG_DSN        SQLAlchemy asyncpg DSN of the database to use. Unset or
                            empty, the suite is skipped and connects to nothing; a
                            named database that does not answer skips it too.
    HERD_TEST_PG_REQUIRED   "1" (or any value not in ("", "0")) turns either skip
                            into an error at setup (herd_common.pg_live_suite).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.database import Base
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.route_assignment import RouteAssignment
from app.services.route_service import (
    get_effective_pinned_routes,
    possibly_installed_routes,
    record_route_active,
    record_route_failed,
    release_route_membership,
    release_unapplied_route_pin,
    route_needs_remove,
)
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, or_, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._route_pin_index import restore_pre_2007_index

_PG = pg_live_target()
PG_DSN = _PG.dsn


pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


EXECUTION_SCHEMA = "execution"
LOCK_TIMEOUT = "5s"


def _engine(schema: str):
    return create_async_engine(
        PG_DSN,
        connect_args={"server_settings": {"search_path": schema, "lock_timeout": LOCK_TIMEOUT}},
    )


@pytest.fixture
async def pg_engine():
    """An engine on a scratch schema holding the ledger as it stood before #2007."""
    execution = _engine(EXECUTION_SCHEMA)
    await assert_connected_schema(execution, EXECUTION_SCHEMA)
    scratch = f"route_pin_order_{uuid.uuid4().hex[:12]}"
    async with execution.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{scratch}"'))
    engine = _engine(scratch)
    try:
        await assert_connected_schema(engine, scratch)
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda c: Base.metadata.create_all(
                    c, tables=[RouteAssignment.__table__, ReservationWiringState.__table__]
                )
            )
        await restore_pre_2007_index(engine)
        yield engine
    finally:
        await engine.dispose()
        async with execution.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{scratch}" CASCADE'))
        await execution.dispose()


@pytest.fixture
def session_factory(pg_engine):
    # expire_on_commit=False mirrors herd_common.database.make_database.
    return async_sessionmaker(pg_engine, expire_on_commit=False)


def _route(n: int) -> dict:
    return {"destination": f"10.{n}.0.0/24", "next_hop": f"192.0.2.{n}", "interface": f"eth{n}"}


MEANT_ROUTES = [_route(1)]
OTHER_ROUTES = [_route(2)]
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
LATER = T0 + timedelta(minutes=1)

# (name, status, created_at, "low" or "high" id) in the order the rows are inserted.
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


class _Ledger:
    """One test's key, its pins, and the foreign pins it seeds."""

    def __init__(self, session_factory):
        self.sf = session_factory
        self.res = uuid.uuid4()
        self.sw = uuid.uuid4()
        self.foreign_res = uuid.uuid4()
        self.foreign_sw = uuid.uuid4()
        low, high = sorted([uuid.uuid4(), uuid.uuid4()])
        self.row_ids = {"low": low, "high": high}
        self.ids: dict[str, uuid.UUID] = {}

    async def _insert(self, res, sw, status, *, routes, intended, at=None, row_id=None):
        async with self.sf() as s:
            row = RouteAssignment(
                id=row_id or uuid.uuid4(),
                reservation_id=res,
                device_id=sw,
                routes=routes,
                status=status,
                intended=intended,
                attempts=1 if status == "FAILED" else 0,
                last_error="seeded" if status == "FAILED" else None,
            )
            if at is not None:
                row.created_at = at
            s.add(row)
            await s.commit()
            return row.id

    async def seed(self, layout, *, intended=None, routes=None):
        routes = routes or {"meant": MEANT_ROUTES, "other": OTHER_ROUTES}
        for res, sw in ((self.foreign_res, self.sw), (self.res, self.foreign_sw)):
            for status in ("ACTIVE", "FAILED"):
                await self._insert(res, sw, status, routes=OTHER_ROUTES, intended="ACTIVE")
        for name, status, at, which in layout:
            self.ids[name] = await self._insert(
                self.res,
                self.sw,
                status,
                routes=routes[name],
                intended=(intended or {}).get(name, "ACTIVE"),
                at=at,
                row_id=self.row_ids[which],
            )

    def _mine(self):
        return or_(
            RouteAssignment.reservation_id.in_([self.res, self.foreign_res]),
            RouteAssignment.device_id.in_([self.sw, self.foreign_sw]),
        )

    async def foreign_snapshot(self) -> dict:
        """Every route_assignments row this test does not own, the foreign pins it
        seeded included, keyed by id."""
        async with self.sf() as s:
            rows = (
                (
                    await s.execute(
                        select(RouteAssignment).where(RouteAssignment.id.not_in(self.ids.values()))
                    )
                )
                .scalars()
                .all()
            )
        return {
            r.id: (r.reservation_id, r.device_id, r.status, r.intended, r.attempts, r.routes)
            for r in rows
        }

    async def pin(self, name: str) -> tuple:
        async with self.sf() as s:
            r = await s.get(RouteAssignment, self.ids[name])
            return r.status, r.intended, r.attempts, r.last_error, r.routes

    async def cleanup(self):
        async with self.sf() as s:
            await s.execute(delete(RouteAssignment).where(self._mine()))
            await s.commit()


@pytest.fixture
async def ledger(session_factory):
    led = _Ledger(session_factory)
    try:
        yield led
    finally:
        await led.cleanup()


@_layouts(ACTIVE_AND_FAILED, TWO_FAILED)
async def test_the_readers_take_the_first_pin_in_the_key_order(ledger, session_factory, layout):
    meant_status = next(status for name, status, _at, _w in layout if name == "meant")
    meant_intended = "RELEASED" if meant_status == "FAILED" else "ACTIVE"
    await ledger.seed(layout, intended={"meant": meant_intended, "other": "ACTIVE"})
    before = await ledger.foreign_snapshot()
    async with session_factory() as s:
        assert await get_effective_pinned_routes(s, ledger.res, ledger.sw) == MEANT_ROUTES
    async with session_factory() as s:
        # The meant pin is ACTIVE or a pending removal (True); the other, a FAILED
        # build, alone answers False.
        assert await route_needs_remove(s, ledger.res, ledger.sw) is True
    async with session_factory() as s:
        installed = await possibly_installed_routes(s, ledger.res, ledger.sw)
    assert installed == (OTHER_ROUTES if meant_status == "ACTIVE" else MEANT_ROUTES)
    assert await ledger.foreign_snapshot() == before


@_layouts(ACTIVE_AND_FAILED)
async def test_a_build_failure_by_key_changes_neither_pin_of_a_key_with_an_active_pin(
    ledger, session_factory, layout
):
    await ledger.seed(layout)
    before = await ledger.foreign_snapshot()
    pins = {name: await ledger.pin(name) for name in ("meant", "other")}
    async with session_factory() as s:
        row = await record_route_failed(
            s, ledger.res, ledger.sw, OTHER_ROUTES, 2, "configure failed", intended="ACTIVE"
        )
    assert row.id == ledger.ids["meant"]
    assert {name: await ledger.pin(name) for name in ("meant", "other")} == pins
    assert await ledger.foreign_snapshot() == before


@_layouts(ACTIVE_AND_FAILED, TWO_FAILED)
async def test_a_release_failure_by_key_is_written_on_the_first_pin_in_the_key_order(
    ledger, session_factory, layout
):
    await ledger.seed(layout)
    before = await ledger.foreign_snapshot()
    other = await ledger.pin("other")
    async with session_factory() as s:
        row = await record_route_failed(
            s, ledger.res, ledger.sw, None, 3, "remove failed", intended="RELEASED"
        )
    assert row.id == ledger.ids["meant"]
    status, intended, _attempts, last_error, routes = await ledger.pin("meant")
    assert (status, intended, last_error, routes) == (
        "FAILED",
        "RELEASED",
        "remove failed",
        MEANT_ROUTES,
    )
    assert await ledger.pin("other") == other
    assert await ledger.foreign_snapshot() == before


@_layouts(ACTIVE_AND_FAILED, TWO_FAILED)
async def test_a_release_by_key_takes_the_first_pin_and_by_row_id_exactly_that_pin(
    ledger, session_factory, layout
):
    await ledger.seed(layout)
    before = await ledger.foreign_snapshot()
    other = await ledger.pin("other")
    async with session_factory() as s:
        row = await release_route_membership(s, ledger.res, ledger.sw)
    assert row is not None and row.id == ledger.ids["meant"]
    assert (await ledger.pin("meant"))[:2] == ("RELEASED", "RELEASED")
    assert await ledger.pin("other") == other
    foreign_id = next(k for k, v in before.items() if v[:2] == (ledger.foreign_res, ledger.sw))
    async with session_factory() as s:
        assert await release_route_membership(s, ledger.res, ledger.sw, row_id=foreign_id) is None
    async with session_factory() as s:
        row = await release_route_membership(s, ledger.res, ledger.sw, row_id=ledger.ids["other"])
    assert row is not None and row.id == ledger.ids["other"]
    assert (await ledger.pin("other"))[:2] == ("RELEASED", "RELEASED")
    assert await ledger.foreign_snapshot() == before


@_layouts(TWO_FAILED)
async def test_a_provision_over_two_failed_pins_settles_the_oldest_active(
    ledger, session_factory, layout
):
    await ledger.seed(layout)
    before = await ledger.foreign_snapshot()
    other = await ledger.pin("other")
    async with session_factory() as s:
        row = await record_route_active(s, ledger.res, ledger.sw, OTHER_ROUTES)
    assert row.id == ledger.ids["meant"]
    status, intended, _attempts, _err, routes = await ledger.pin("meant")
    assert (status, intended, routes) == ("ACTIVE", "ACTIVE", OTHER_ROUTES)
    assert await ledger.pin("other") == other
    assert await ledger.foreign_snapshot() == before


@_layouts(TWO_FAILED)
async def test_an_unapplied_pin_release_of_two_empty_failed_pins_releases_the_oldest(
    ledger, session_factory, layout
):
    await ledger.seed(layout, routes={"meant": [], "other": []})
    before = await ledger.foreign_snapshot()
    other = await ledger.pin("other")
    async with session_factory() as s:
        row = await release_unapplied_route_pin(s, ledger.res, ledger.sw)
    assert row is not None and row.id == ledger.ids["meant"]
    assert (await ledger.pin("meant"))[:2] == ("RELEASED", "RELEASED")
    assert await ledger.pin("other") == other
    assert await ledger.foreign_snapshot() == before
