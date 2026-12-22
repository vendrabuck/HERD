"""Postgres-live proof that no two wiring passes of one reservation run at once (#2107).

Invariant: after any interleaving of the sweep's pass with consumer passes on this or
another replica, the reservation's wiring ends at cabling's latest fork with no further
save, and the recorded applied version never goes down.

- A consumer pass that arrives while the sweep's pass of the same reservation runs
  waits for it (the in-process half of the pass slot), then applies its own version on
  top: the ledger ends as cabling intends, one live row per key, the version stamped by
  the later pass.
- A sweep that finds the consumer's pass of the reservation running leaves it alone:
  no corroboration read, no driver call; once that pass stamped, nothing is owed.
- Another replica (a process with its own in-process locks, `_as_another_replica`):
  its consumer pass of a newer save waits for the sweep's pass on the advisory lock and
  keeps its build (the reviewer's race 1); a sweep finds its consumer pass running and
  is refused the lock; two replicas' sweeps never reconcile one reservation at once.
  The pass holds the lock on a connection that is idle, outside any transaction.
- Two concurrent stamps leave the higher version whatever their order (race 2).
- A lost lock (issue #2115): with the pass's lock backend terminated mid-pass, the pass
  stops at its next check (before L1, or before L2 when the loss lands inside L1's
  drive) with no later layer and no stamp; a newer pass that entered after the
  termination applies alone and the stale one undoes none of it. Both passes (the
  consumer's and the sweep's) complete on a pool of 2 + 0 connections, with no pooled
  connection held for either lock. The lock's own session ends with the pass, also
  when its unlock raised on a live connection, so the next pass gets the lock.

The overlap is staged with events (a fork read that waits), never timing.

Used ledger: every test runs on random reservation and switch ids, runs a real pass of
a foreign reservation on its own switches first, snapshots every row that is not the
test's own before and after and asserts nothing changed, and deletes its own and the
foreign rows in a finally.

Env contract identical to the other execution live-pg suites:
    HERD_TEST_PG_DSN        SQLAlchemy asyncpg DSN of the database to use. Unset or
                            empty, the suite is skipped and connects to nothing; a
                            named database that does not answer skips it too.
    HERD_TEST_PG_REQUIRED   "1" (or any value not in ("", "0")) turns either skip
                            into an error at setup (herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import threading
import uuid
import weakref
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.config import settings
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.services import l1_assignment_service, nats_consumer
from app.services.l1_assignment_service import stamp_last_applied
from app.services.nats_consumer import (
    WIRING_PASS_LOCK_PREFIX,
    WiringPassLockLost,
    handle_wiring_changed,
)
from app.services.wiring_lag_sweep import LagSweepMemory, run_wiring_lag_sweep
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._upstream_stub import StubUpstreamReader, always

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


EXECUTION_SCHEMA = "execution"
COORDINATION_TIMEOUT = 10
# Far older than the redelivery window at any run's real time.
OLD = datetime(2026, 1, 1, tzinfo=timezone.utc)
TEMPLATE = {"id": "tmpl-1", "name": "T", "sections": []}
SUCCESS = {"success": True, "output": {"result": True}, "error": None, "duration_ms": 1}


@pytest.fixture
async def sessions():
    engine = create_async_engine(
        PG_DSN,
        connect_args={"server_settings": {"search_path": EXECUTION_SCHEMA, "lock_timeout": "5s"}},
    )
    await assert_connected_schema(engine, EXECUTION_SCHEMA)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    yield maker
    await engine.dispose()


class _Lab:
    """Random switches and servers for one reservation, its wires, and the stub reads."""

    def __init__(self):
        self.res = str(uuid.uuid4())
        self.sw, self.sw_b, self.sw_c = (str(uuid.uuid4()) for _ in range(3))
        self.dut = [str(uuid.uuid4()) for _ in range(5)]
        self.devices = {
            **{s: self._dev(s, "Layer 1 Switch") for s in (self.sw, self.sw_b, self.sw_c)},
            **{d: self._dev(d, "Server") for d in self.dut},
        }
        d = self.dut
        self.kept = [
            self._wire(d[0], "eth0", self.sw, "1/1", "e1"),
            self._wire(self.sw, "1/2", d[1], "eth0", "e1"),
        ]
        self.removed = [
            self._wire(d[0], "eth1", self.sw_b, "2/1", "e2"),
            self._wire(self.sw_b, "2/2", d[2], "eth0", "e2"),
        ]
        self.added = [
            self._wire(d[3], "eth0", self.sw_c, "3/1", "e3"),
            self._wire(self.sw_c, "3/2", d[4], "eth0", "e3"),
        ]

    @staticmethod
    def _dev(device_id, ctype):
        return {
            "id": device_id,
            "name": ctype,
            "template_id": "tmpl-1",
            "driver_id": str(uuid.uuid5(uuid.NAMESPACE_OID, device_id)),
            "driver_sha256": "sha",
            "driver_filename": "driver.zip",
            "connection_type": ctype,
            "field_data": {"ip": "10.0.0.1"},
        }

    @staticmethod
    def _wire(device_a, port_a, device_b, port_b, edge_key):
        return {
            "device_a_id": device_a,
            "port_a": port_a,
            "device_b_id": device_b,
            "port_b": port_b,
            "layer": "L1",
            "physical_connection_id": None,
            "edge_key": edge_key,
        }

    def reader(self, fork_intents):
        return StubUpstreamReader(
            devices=lambda dev: self.devices.get(str(dev)),
            templates=always(TEMPLATE),
            fork_intents=fork_intents,
            protected_ports=always(()),
        )


class _HeldRead:
    """A fork read that, once armed, waits for `release` before it answers `wires`."""

    def __init__(self, wires):
        self.wires = wires
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, _reservation_id):
        self.entered.set()
        await self.release.wait()
        return self.wires


def _driver_stack(calls):
    def _sandbox(driver_path, action, context, **kwargs):
        calls.append((context.get("HERD_device_id"), action))
        return SUCCESS

    stack = ExitStack()
    stack.enter_context(
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/d"))
    )
    stack.enter_context(
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=_sandbox)
    )
    return stack


def _upstream(entries, requests):
    def _answer(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        url = str(request.url)
        if url.startswith(f"{settings.cabling_service_url}/internal/forks"):
            return httpx.Response(200, json={"forks": entries, "total": len(entries)})
        if url.startswith(f"{settings.reservations_service_url}/internal/"):
            return httpx.Response(200, json={"status": "ACTIVE"})
        return httpx.Response(599)

    return httpx.AsyncClient(transport=httpx.MockTransport(_answer))


def _entry(lab, version):
    return {
        "reservation_id": lab.res,
        "latest_fork_version": version,
        "latest_saved_at": OLD.isoformat(),
    }


def _factory(maker):
    def _get():
        return maker()

    return _get


async def _rows(maker, reservation_ids, own: bool):
    ids = [uuid.UUID(r) for r in reservation_ids]
    async with maker() as s:
        l1 = select(L1ConnectionAssignment)
        state = select(ReservationWiringState)
        if own:
            l1 = l1.where(L1ConnectionAssignment.reservation_id.in_(ids))
            state = state.where(ReservationWiringState.reservation_id.in_(ids))
        else:
            l1 = l1.where(L1ConnectionAssignment.reservation_id.notin_(ids))
            state = state.where(ReservationWiringState.reservation_id.notin_(ids))
        l1_rows = [
            (r.id, str(r.switch_device_id), r.status, r.intended, r.claimed_until)
            for r in (await s.execute(l1)).scalars()
        ]
        states = [
            (r.reservation_id, r.last_applied_fork_version, r.frozen)
            for r in (await s.execute(state)).scalars()
        ]
    return sorted(l1_rows, key=str), sorted(states, key=str)


async def _live_by_switch(maker, lab):
    rows, _states = await _rows(maker, [lab.res], own=True)
    return sorted((switch, status) for _id, switch, status, _i, _c in rows)


async def _stamp(maker, lab):
    async with maker() as s:
        state = await s.get(ReservationWiringState, uuid.UUID(lab.res))
    return state.last_applied_fork_version


async def _cleanup(maker, reservation_ids):
    ids = [uuid.UUID(r) for r in reservation_ids]
    async with maker() as s:
        await s.execute(
            delete(L1ConnectionAssignment).where(L1ConnectionAssignment.reservation_id.in_(ids))
        )
        await s.execute(
            delete(ReservationWiringState).where(ReservationWiringState.reservation_id.in_(ids))
        )
        await s.commit()


async def _two_labs_wired(maker, calls):
    """The test's reservation and a foreign one, each with a real version-1 pass."""
    lab, foreign = _Lab(), _Lab()
    with _driver_stack(calls):
        for one in (foreign, lab):
            await handle_wiring_changed(
                {"reservation_id": one.res, "fork_version": 1},
                _factory(maker),
                reader=one.reader(always([*one.kept, *one.removed])),
            )
    return lab, foreign


@contextmanager
def _as_another_replica():
    """Passes that look up their in-process lock inside this block act as another
    process: they get a lock map of their own, so only the advisory lock can keep them
    apart from a pass of this process."""
    with patch.object(nats_consumer, "_WIRING_PASS_LOCKS", weakref.WeakValueDictionary()):
        yield


_PASS_LOCK_ROWS = """
    SELECT l.granted, a.state
    FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
    WHERE l.locktype = 'advisory'
      AND l.objid = (hashtext(:key)::bigint & 4294967295)::oid
"""


async def _pass_lock_rows(maker, lab):
    """(granted, backend state) of every session holding or waiting for the lab's
    cross-replica pass lock."""
    async with maker() as s:
        rows = await s.execute(
            text(_PASS_LOCK_ROWS), {"key": f"{WIRING_PASS_LOCK_PREFIX}{lab.res}"}
        )
        return sorted((bool(granted), state) for granted, state in rows)


async def _until_waiting_or_done(maker, lab, task):
    """Return once `task` has finished or waits for the lab's pass lock."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + COORDINATION_TIMEOUT
    while loop.time() < deadline:
        if task.done() or (False, "active") in await _pass_lock_rows(maker, lab):
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the pass neither finished nor waited for the pass lock")


async def test_a_consumer_pass_inside_the_sweeps_pass_waits_and_then_applies_on_top(sessions):
    calls: list[tuple[str, str]] = []
    lab, foreign = await _two_labs_wired(sessions, calls)
    try:
        before_foreign = await _rows(sessions, [lab.res, foreign.res], own=False)
        # Cabling holds version 3 (the link e2 removed at 2, e3 added at 3); version 2
        # was dead-lettered. The sweep's fork read answers cabling's current set.
        held = _HeldRead([*lab.kept, *lab.added])
        requests: list[str] = []
        client = _upstream([_entry(lab, 2)], requests)
        calls.clear()
        with _driver_stack(calls):
            sweep = asyncio.create_task(
                run_wiring_lag_sweep(
                    _factory(sessions),
                    client=client,
                    reader=lab.reader(held),
                    memory=LagSweepMemory(),
                )
            )
            await asyncio.wait_for(held.entered.wait(), COORDINATION_TIMEOUT)
            consumer = asyncio.create_task(
                handle_wiring_changed(
                    {
                        "reservation_id": lab.res,
                        "fork_version": 3,
                        "released": [],
                        "built": lab.added,
                    },
                    _factory(sessions),
                    reader=lab.reader(always([*lab.kept, *lab.added])),
                )
            )
            await asyncio.sleep(0.2)
            assert not consumer.done(), "the consumer's pass waits for the sweep's"
            assert calls == [] and await _stamp(sessions, lab) == 1
            held.release.set()
            stats = await asyncio.wait_for(sweep, COORDINATION_TIMEOUT)
            outcome = await asyncio.wait_for(consumer, COORDINATION_TIMEOUT)

        assert stats["reconciled"] == 1
        assert outcome == "applied"
        assert await _stamp(sessions, lab) == 3
        assert await _live_by_switch(sessions, lab) == sorted(
            [(lab.sw, "ACTIVE"), (lab.sw_b, "RELEASED"), (lab.sw_c, "ACTIVE")]
        )
        assert [d for d, a in calls if a == "disconnect_ports"] == [lab.sw_b]
        assert [d for d, a in calls if a == "connect_ports"] == [lab.sw_c], (
            "the consumer's carried build finds the sweep's row and drives nothing again"
        )
        assert await _rows(sessions, [lab.res, foreign.res], own=False) == before_foreign
    finally:
        await _cleanup(sessions, [lab.res, foreign.res])


async def test_a_sweep_that_finds_the_consumers_pass_running_leaves_the_reservation_to_it(
    sessions,
):
    calls: list[tuple[str, str]] = []
    lab, foreign = await _two_labs_wired(sessions, calls)
    try:
        held = _HeldRead(lab.kept)
        calls.clear()
        requests: list[str] = []
        with _driver_stack(calls):
            consumer = asyncio.create_task(
                handle_wiring_changed(
                    {"reservation_id": lab.res, "fork_version": 2},
                    _factory(sessions),
                    reader=lab.reader(held),
                )
            )
            await asyncio.wait_for(held.entered.wait(), COORDINATION_TIMEOUT)
            sweep = asyncio.create_task(
                run_wiring_lag_sweep(
                    _factory(sessions),
                    client=_upstream([_entry(lab, 2)], requests),
                    reader=lab.reader(always(lab.kept)),
                    memory=LagSweepMemory(),
                )
            )
            done, _pending = await asyncio.wait({sweep}, timeout=COORDINATION_TIMEOUT)
            held.release.set()
            assert done, "the sweep waited on the consumer's pass instead of leaving it"
            stats = sweep.result()
            assert (stats["lagging"], stats["busy"], stats["attempted"]) == (1, 1, 0)
            assert requests == ["/internal/forks"] and calls == []
            held.release.set()
            await asyncio.wait_for(consumer, COORDINATION_TIMEOUT)
            stats = await run_wiring_lag_sweep(
                _factory(sessions),
                client=_upstream([_entry(lab, 2)], requests),
                reader=lab.reader(always(lab.kept)),
                memory=LagSweepMemory(),
            )
        assert stats["lagging"] == 0
        assert await _stamp(sessions, lab) == 2
        assert [d for d, a in calls if a == "disconnect_ports"] == [lab.sw_b]
    finally:
        await _cleanup(sessions, [lab.res, foreign.res])


async def test_two_replicas_sweeps_never_reconcile_one_reservation_at_once(sessions):
    calls: list[tuple[str, str]] = []
    lab, foreign = await _two_labs_wired(sessions, calls)
    try:
        before_foreign = await _rows(sessions, [lab.res, foreign.res], own=False)
        held = _HeldRead(lab.kept)
        first_requests: list[str] = []
        second_requests: list[str] = []
        calls.clear()
        with _driver_stack(calls):
            first = asyncio.create_task(
                run_wiring_lag_sweep(
                    _factory(sessions),
                    client=_upstream([_entry(lab, 2)], first_requests),
                    reader=lab.reader(held),
                    memory=LagSweepMemory(),
                )
            )
            await asyncio.wait_for(held.entered.wait(), COORDINATION_TIMEOUT)
            # A second process: it does not see the first's in-process pass lock.
            with _as_another_replica():
                second_task = asyncio.create_task(
                    run_wiring_lag_sweep(
                        _factory(sessions),
                        client=_upstream([_entry(lab, 2)], second_requests),
                        reader=lab.reader(always(lab.kept)),
                        memory=LagSweepMemory(),
                    )
                )
                done, _pending = await asyncio.wait({second_task}, timeout=COORDINATION_TIMEOUT)
            held.release.set()
            assert done, "the second replica's sweep waited instead of leaving the reservation"
            second = second_task.result()
            first_stats = await asyncio.wait_for(first, COORDINATION_TIMEOUT)

        assert (second["busy"], second["attempted"], second_requests) == (
            1,
            0,
            ["/internal/forks"],
        )
        assert (first_stats["reconciled"], first_stats["busy"]) == (1, 0)
        assert [d for d, a in calls if a == "disconnect_ports"] == [lab.sw_b]
        assert await _stamp(sessions, lab) == 2
        assert await _rows(sessions, [lab.res, foreign.res], own=False) == before_foreign
    finally:
        await _cleanup(sessions, [lab.res, foreign.res])


async def test_another_replicas_consumer_pass_waits_for_the_sweeps_pass_and_keeps_its_build(
    sessions,
):
    """The reviewer's race 1, staged: replica A's sweep reconciles version 2 from the
    intent it read (kept only). While its protected-port read is in flight, replica B's
    consumer gets a fresh save, version 3, which builds e3 on switch C. B waits for the
    pass lock A holds, so A's pass ends first (e2 released, stamped 2) and B's carried
    build lands on top: e3 stays live and the stamp is 3. Without the lock, B finished
    first and A's stale intent released e3 while the stamp read 3, so no later tick saw
    a lag. A holds the lock on a connection that is idle, not in a transaction."""
    calls: list[tuple[str, str]] = []
    lab, foreign = await _two_labs_wired(sessions, calls)
    try:
        before_foreign = await _rows(sessions, [lab.res, foreign.res], own=False)
        entered, release = asyncio.Event(), asyncio.Event()
        armed = {"first": True}

        async def _held_protected(_device):
            if armed["first"]:
                armed["first"] = False
                entered.set()
                await release.wait()
            return ()

        sweep_reader = StubUpstreamReader(
            devices=lambda dev: lab.devices.get(str(dev)),
            templates=always(TEMPLATE),
            fork_intents=always(lab.kept),
            protected_ports=_held_protected,
        )
        calls.clear()
        with _driver_stack(calls):
            sweep = asyncio.create_task(
                run_wiring_lag_sweep(
                    _factory(sessions),
                    client=_upstream([_entry(lab, 2)], []),
                    reader=sweep_reader,
                    memory=LagSweepMemory(),
                )
            )
            await asyncio.wait_for(entered.wait(), COORDINATION_TIMEOUT)
            assert await _pass_lock_rows(sessions, lab) == [(True, "idle")], (
                "the sweep's pass holds the lock on a connection with no open transaction"
            )
            with _as_another_replica():
                consumer = asyncio.create_task(
                    handle_wiring_changed(
                        {
                            "reservation_id": lab.res,
                            "fork_version": 3,
                            "released": lab.removed,
                            "built": lab.added,
                        },
                        _factory(sessions),
                        reader=lab.reader(always([*lab.kept, *lab.added])),
                    )
                )
                await _until_waiting_or_done(sessions, lab, consumer)
            release.set()
            stats = await asyncio.wait_for(sweep, COORDINATION_TIMEOUT)
            outcome = await asyncio.wait_for(consumer, COORDINATION_TIMEOUT)

        assert (stats["reconciled"], outcome) == (1, "applied")
        assert await _live_by_switch(sessions, lab) == sorted(
            [(lab.sw, "ACTIVE"), (lab.sw_b, "RELEASED"), (lab.sw_c, "ACTIVE")]
        ), "cabling's version 3: e1 and e3 live, e2 released"
        assert await _stamp(sessions, lab) == 3
        assert [d for d, a in calls if a == "disconnect_ports"] == [lab.sw_b]
        assert [d for d, a in calls if a == "connect_ports"] == [lab.sw_c]
        assert await _pass_lock_rows(sessions, lab) == [], "both passes released the lock"
        assert await _rows(sessions, [lab.res, foreign.res], own=False) == before_foreign
    finally:
        await _cleanup(sessions, [lab.res, foreign.res])


async def test_a_sweep_leaves_a_reservation_whose_pass_runs_on_another_replica(sessions):
    """The other order: replica B's consumer pass of version 2 is in flight (its fork
    read waits). Replica A's sweep, which cannot see B's in-process lock, is refused
    the pass lock: busy, no corroboration read, no driver call. B then finishes alone."""
    calls: list[tuple[str, str]] = []
    lab, foreign = await _two_labs_wired(sessions, calls)
    try:
        held = _HeldRead(lab.kept)
        requests: list[str] = []
        calls.clear()
        with _driver_stack(calls):
            with _as_another_replica():
                consumer = asyncio.create_task(
                    handle_wiring_changed(
                        {"reservation_id": lab.res, "fork_version": 2},
                        _factory(sessions),
                        reader=lab.reader(held),
                    )
                )
                await asyncio.wait_for(held.entered.wait(), COORDINATION_TIMEOUT)
            sweep = asyncio.create_task(
                run_wiring_lag_sweep(
                    _factory(sessions),
                    client=_upstream([_entry(lab, 2)], requests),
                    reader=lab.reader(always(lab.kept)),
                    memory=LagSweepMemory(),
                )
            )
            done, _pending = await asyncio.wait({sweep}, timeout=COORDINATION_TIMEOUT)
            held.release.set()
            assert done, "the sweep waited for the other replica's pass instead of leaving it"
            stats = sweep.result()
            sweep_calls = list(calls)
            await asyncio.wait_for(consumer, COORDINATION_TIMEOUT)

        assert (stats["busy"], stats["attempted"], stats["reconciled"]) == (1, 0, 0)
        assert requests == ["/internal/forks"], "no corroboration read"
        assert sweep_calls == [], "nothing driven while the other replica's pass ran"
        assert await _stamp(sessions, lab) == 2
        assert [d for d, a in calls if a == "disconnect_ports"] == [lab.sw_b]
    finally:
        await _cleanup(sessions, [lab.res, foreign.res])


async def _backend_pid(session) -> int:
    return (await session.execute(text("SELECT pg_backend_pid()"))).scalar_one()


async def _until_done_or_lock_wait(maker, task, pid):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + COORDINATION_TIMEOUT
    while loop.time() < deadline:
        if task.done():
            return
        async with maker() as s:
            waiting = (
                await s.execute(
                    text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"),
                    {"pid": pid},
                )
            ).scalar_one_or_none()
        if waiting == "Lock":
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the second stamp neither finished nor waited for a lock")


@pytest.mark.parametrize("row", ["existing", "missing"])
@pytest.mark.parametrize("first, second", [(2, 3), (3, 2)], ids=["lower-first", "higher-first"])
async def test_two_stamp_writers_leave_the_higher_version(sessions, row, first, second):
    """The reviewer's race 2: writer A stamps `first`; right after A's first statement,
    before A commits, writer B stamps `second` on another connection and runs until it
    finishes or waits for A's row. Whatever the order, the marker ends at 3 and never
    goes down. A read-then-write stamp read 1 in A, let B commit 3, then wrote 2 over it."""
    rid = uuid.uuid4()
    try:
        if row == "existing":
            async with sessions() as s:
                s.add(ReservationWiringState(reservation_id=rid, last_applied_fork_version=1))
                await s.commit()
        async with sessions() as a, sessions() as b:
            b_pid = await _backend_pid(b)
            real_execute = a.execute
            state = {"b": None}

            async def _execute_then_let_b_in(*args, **kwargs):
                result = await real_execute(*args, **kwargs)
                if state["b"] is None:
                    state["b"] = asyncio.create_task(stamp_last_applied(b, rid, second))
                    await _until_done_or_lock_wait(sessions, state["b"], b_pid)
                return result

            a.execute = _execute_then_let_b_in
            await asyncio.wait_for(stamp_last_applied(a, rid, first), COORDINATION_TIMEOUT)
            await asyncio.wait_for(state["b"], COORDINATION_TIMEOUT)
        async with sessions() as s:
            final = await s.get(ReservationWiringState, rid)
        assert final.last_applied_fork_version == 3
        assert final.frozen is False
    finally:
        await _cleanup(sessions, [str(rid)])


# --- a lost lock, a small pool, the lock session's end (issue #2115) -------------------

# The backends holding the session lock on :key: session_lock_held's predicate
# (herd_common.advisory_lock), for any backend rather than this one.
_LOCK_HOLDER = """
    SELECT l.pid
    FROM pg_locks AS l, (SELECT hashtext(:key)::bigint AS k) AS h
    WHERE l.locktype = 'advisory'
      AND l.granted
      AND l.objsubid = 1
      AND l.classid::bigint = ((h.k >> 32) & 4294967295)
      AND l.objid::bigint = (h.k & 4294967295)
"""


async def _lock_holders(maker, lab) -> list[int]:
    async with maker() as s:
        rows = await s.execute(text(_LOCK_HOLDER), {"key": f"{WIRING_PASS_LOCK_PREFIX}{lab.res}"})
        return [pid for (pid,) in rows]


async def _until_backend_gone(maker, pid):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + COORDINATION_TIMEOUT
    while loop.time() < deadline:
        async with maker() as s:
            alive = (
                await s.execute(
                    text("SELECT count(*) FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid}
                )
            ).scalar_one()
        if not alive:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"backend {pid} is still alive")


async def _terminate_lock_backend(maker, lab) -> None:
    [pid] = await _lock_holders(maker, lab)
    async with maker() as s:
        terminated = (
            await s.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
        ).scalar_one()
    assert terminated
    await _until_backend_gone(maker, pid)


@contextmanager
def _layer_spies(entered):
    """Record entry into the pass's L2 and L3 layers and its stamp, then run them."""
    real_l2 = nats_consumer._reconcile_l2_memberships
    real_l3 = nats_consumer._reconcile_l3_adjacency
    real_stamp = l1_assignment_service.stamp_last_applied

    async def _l2(*args, **kwargs):
        entered.append("l2")
        return await real_l2(*args, **kwargs)

    async def _l3(*args, **kwargs):
        entered.append("l3")
        return await real_l3(*args, **kwargs)

    async def _stamp_spy(db, reservation_id, version):
        entered.append(("stamp", str(reservation_id), version))
        return await real_stamp(db, reservation_id, version)

    with (
        patch.object(nats_consumer, "_reconcile_l2_memberships", new=_l2),
        patch.object(nats_consumer, "_reconcile_l3_adjacency", new=_l3),
        patch.object(l1_assignment_service, "stamp_last_applied", new=_stamp_spy),
    ):
        yield


def _gated_driver_stack(calls, switch, action, inside, release):
    """Like _driver_stack, but the first `action` on `switch` signals `inside` and then
    blocks its worker thread until `release` (bounded)."""

    def _sandbox(driver_path, act, context, **kwargs):
        device = context.get("HERD_device_id")
        calls.append((device, act))
        if device == switch and act == action and not inside.is_set():
            inside.set()
            assert release.wait(COORDINATION_TIMEOUT), "the test never released the drive"
        return SUCCESS

    stack = ExitStack()
    stack.enter_context(
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/d"))
    )
    stack.enter_context(
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=_sandbox)
    )
    return stack


async def test_a_pass_whose_lock_backend_is_terminated_before_l1_drives_nothing(sessions):
    """Replica A's carried pass of version 2 (release e2) reads its fork; while it waits
    there, its lock backend is terminated. Replica B's heal of version 3 (cabling now
    keeps e2 and adds e3) enters at once, applies alone, and stamps 3. A then finds its
    lock gone at the L1 check: it drives nothing, enters no later layer, stamps nothing,
    so e2 stays live. Without the check, A released e2 under B's newer build."""
    calls: list[tuple[str, str]] = []
    lab, foreign = await _two_labs_wired(sessions, calls)
    try:
        before_foreign = await _rows(sessions, [lab.res, foreign.res], own=False)
        held = _HeldRead(lab.kept)
        layers: list = []
        calls.clear()
        with _driver_stack(calls), _layer_spies(layers):
            stale = asyncio.create_task(
                handle_wiring_changed(
                    {
                        "reservation_id": lab.res,
                        "fork_version": 2,
                        "released": lab.removed,
                        "built": [],
                    },
                    _factory(sessions),
                    reader=lab.reader(held),
                )
            )
            await asyncio.wait_for(held.entered.wait(), COORDINATION_TIMEOUT)
            await _terminate_lock_backend(sessions, lab)
            with _as_another_replica():
                newer = await asyncio.wait_for(
                    handle_wiring_changed(
                        {"reservation_id": lab.res, "fork_version": 3},
                        _factory(sessions),
                        reader=lab.reader(always([*lab.kept, *lab.removed, *lab.added])),
                    ),
                    COORDINATION_TIMEOUT,
                )
            assert newer == "applied" and not stale.done(), "B ran while A still waited"
            newer_calls, newer_layers = list(calls), list(layers)
            held.release.set()
            with pytest.raises(WiringPassLockLost, match="^l1$"):
                await asyncio.wait_for(stale, COORDINATION_TIMEOUT)

        assert newer_layers == ["l2", "l3", ("stamp", lab.res, 3)]
        assert layers == newer_layers, "A entered no layer and stamped nothing"
        assert calls == newer_calls, "A made no driver call"
        assert [d for d, a in calls if a == "disconnect_ports"] == []
        assert [d for d, a in calls if a == "connect_ports"] == [lab.sw_c]
        assert await _stamp(sessions, lab) == 3
        assert await _live_by_switch(sessions, lab) == sorted(
            [(lab.sw, "ACTIVE"), (lab.sw_b, "ACTIVE"), (lab.sw_c, "ACTIVE")]
        ), "B's version 3 stands: e2 kept, e3 built"
        assert await _lock_holders(sessions, lab) == []
        assert await _rows(sessions, [lab.res, foreign.res], own=False) == before_foreign
    finally:
        await _cleanup(sessions, [lab.res, foreign.res])


async def test_a_pass_whose_lock_backend_is_terminated_inside_l1_stops_before_l2(sessions):
    """The loss lands while A's L1 drive is in flight (the window no check closes): the
    L1 layer it is in finishes, then the check before L2 stops the pass, with no L2 or L3
    entered and no stamp. The redelivery, a pass entering after the termination, then
    applies alone and stamps 2."""
    calls: list[tuple[str, str]] = []
    lab, foreign = await _two_labs_wired(sessions, calls)
    try:
        before_foreign = await _rows(sessions, [lab.res, foreign.res], own=False)
        inside, release = threading.Event(), threading.Event()
        layers: list = []
        event = {
            "reservation_id": lab.res,
            "fork_version": 2,
            "released": lab.removed,
            "built": lab.added,
        }
        calls.clear()
        with (
            _gated_driver_stack(calls, lab.sw_b, "disconnect_ports", inside, release),
            _layer_spies(layers),
        ):
            stale = asyncio.create_task(
                handle_wiring_changed(
                    event,
                    _factory(sessions),
                    reader=lab.reader(always([*lab.kept, *lab.added])),
                )
            )
            assert await asyncio.to_thread(inside.wait, COORDINATION_TIMEOUT)
            await _terminate_lock_backend(sessions, lab)
            release.set()
            with pytest.raises(WiringPassLockLost, match="^l2$"):
                await asyncio.wait_for(stale, COORDINATION_TIMEOUT)
            assert layers == [], "no L2, no L3, no stamp after the loss"
            assert await _stamp(sessions, lab) == 1
            assert await _live_by_switch(sessions, lab) == sorted(
                [(lab.sw, "ACTIVE"), (lab.sw_b, "RELEASED"), (lab.sw_c, "ACTIVE")]
            ), "the L1 layer in flight when the lock went finished"
            assert await _lock_holders(sessions, lab) == []
            stale_calls = list(calls)

            redelivered = await asyncio.wait_for(
                handle_wiring_changed(
                    event,
                    _factory(sessions),
                    reader=lab.reader(always([*lab.kept, *lab.added])),
                ),
                COORDINATION_TIMEOUT,
            )

        assert redelivered == "applied"
        assert layers == ["l2", "l3", ("stamp", lab.res, 2)]
        assert [d for d, a in stale_calls if a == "disconnect_ports"] == [lab.sw_b]
        assert [d for d, a in stale_calls if a == "connect_ports"] == [lab.sw_c]
        assert [a for _d, a in calls[len(stale_calls) :] if a.endswith("_ports")] == [], (
            "the redelivery found the build and release recorded and drove nothing again"
        )
        assert await _stamp(sessions, lab) == 2
        assert await _rows(sessions, [lab.res, foreign.res], own=False) == before_foreign
    finally:
        await _cleanup(sessions, [lab.res, foreign.res])


async def test_the_consumers_and_the_sweeps_passes_complete_on_a_two_connection_pool(
    sessions,
):
    """DB_POOL_SIZE=2, DB_MAX_OVERFLOW=0: the consumer's pass of one reservation and the
    sweep's pass of another both hold their pass locks at once, and neither holds a
    pooled connection for it, so both read, drive, and stamp. With the lock on a pooled
    connection each held one of the two and waited for the other until the pool timed
    out."""
    calls: list[tuple[str, str]] = []
    lab, other = await _two_labs_wired(sessions, calls)
    small = create_async_engine(
        PG_DSN,
        pool_size=2,
        max_overflow=0,
        pool_timeout=5,
        connect_args={"server_settings": {"search_path": EXECUTION_SCHEMA, "lock_timeout": "5s"}},
    )
    small_maker = async_sessionmaker(small, expire_on_commit=False)
    try:
        consumer_read, sweep_read = _HeldRead(lab.kept), _HeldRead(other.kept)
        calls.clear()
        with _driver_stack(calls):
            consumer = asyncio.create_task(
                handle_wiring_changed(
                    {"reservation_id": lab.res, "fork_version": 2},
                    _factory(small_maker),
                    reader=lab.reader(consumer_read),
                )
            )
            await asyncio.wait_for(consumer_read.entered.wait(), COORDINATION_TIMEOUT)
            sweep = asyncio.create_task(
                run_wiring_lag_sweep(
                    _factory(small_maker),
                    client=_upstream([_entry(other, 2)], []),
                    reader=other.reader(sweep_read),
                    memory=LagSweepMemory(),
                )
            )
            await asyncio.wait_for(sweep_read.entered.wait(), COORDINATION_TIMEOUT)
            assert len(await _lock_holders(sessions, lab)) == 1
            assert len(await _lock_holders(sessions, other)) == 1
            assert small.pool.checkedout() == 0, "no pooled connection is held for a lock"
            consumer_read.release.set()
            sweep_read.release.set()
            outcome = await asyncio.wait_for(consumer, COORDINATION_TIMEOUT)
            stats = await asyncio.wait_for(sweep, COORDINATION_TIMEOUT)

        assert (outcome, stats["reconciled"], stats["failed"]) == ("applied", 1, 0)
        assert await _stamp(sessions, lab) == 2 and await _stamp(sessions, other) == 2
        assert sorted(d for d, a in calls if a == "disconnect_ports") == sorted(
            [lab.sw_b, other.sw_b]
        )
        assert small.pool.checkedout() == 0
    finally:
        await small.dispose()
        await _cleanup(sessions, [lab.res, other.res])


async def test_a_pass_ends_its_lock_session_when_it_ends(sessions):
    calls: list[tuple[str, str]] = []
    lab, foreign = await _two_labs_wired(sessions, calls)
    try:
        held = _HeldRead(lab.kept)
        with _driver_stack(calls):
            task = asyncio.create_task(
                handle_wiring_changed(
                    {"reservation_id": lab.res, "fork_version": 2},
                    _factory(sessions),
                    reader=lab.reader(held),
                )
            )
            await asyncio.wait_for(held.entered.wait(), COORDINATION_TIMEOUT)
            [pid] = await _lock_holders(sessions, lab)
            held.release.set()
            assert await asyncio.wait_for(task, COORDINATION_TIMEOUT) == "applied"
        await _until_backend_gone(sessions, pid)
    finally:
        await _cleanup(sessions, [lab.res, foreign.res])


async def test_an_unlock_that_raises_on_a_live_connection_still_frees_the_lock(sessions):
    """The unlock raises with the connection alive, so the lock is still held on it; the
    slot then invalidates the connection, which ends its session, and the next pass of
    the reservation from the same pool gets the lock at once."""
    calls: list[tuple[str, str]] = []
    lab, foreign = await _two_labs_wired(sessions, calls)
    try:
        holders: list[list[int]] = []

        async def _unlock_fails(conn, key):
            holders.append(await _lock_holders(sessions, lab))
            raise RuntimeError("unlock interrupted")

        with _driver_stack(calls):
            with patch.object(nats_consumer, "session_unlock", new=_unlock_fails):
                with pytest.raises(RuntimeError, match="unlock interrupted"):
                    await handle_wiring_changed(
                        {"reservation_id": lab.res, "fork_version": 2},
                        _factory(sessions),
                        reader=lab.reader(always(lab.kept)),
                    )
            assert len(holders) == 1 and len(holders[0]) == 1, "the lock was held at unlock"
            await _until_backend_gone(sessions, holders[0][0])
            outcome = await asyncio.wait_for(
                handle_wiring_changed(
                    {"reservation_id": lab.res, "fork_version": 3},
                    _factory(sessions),
                    reader=lab.reader(always([*lab.kept, *lab.added])),
                ),
                COORDINATION_TIMEOUT,
            )
        assert outcome == "applied"
        assert await _stamp(sessions, lab) == 3
        assert await _lock_holders(sessions, lab) == []
    finally:
        await _cleanup(sessions, [lab.res, foreign.res])
