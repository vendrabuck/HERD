"""Postgres-live proof that the wiring lag sweep stays apart from other passes (#2107).

Invariant: a change cabling has accepted is applied to the switches without anyone
having to notice, and the sweep that applies it never runs a second pass of a
reservation beside one already running.

- A consumer pass that arrives while the sweep's pass of the same reservation runs
  waits for it (the in-process pass lock), then applies its own version on top: the
  ledger ends as cabling intends, one live row per key, the version stamped by the
  later pass.
- A sweep that finds the consumer's pass of the reservation running leaves it alone:
  no corroboration read, no driver call; once that pass stamped, nothing is owed.
- Two replicas' sweeps (two processes, so neither sees the other's pass lock) never
  reconcile one reservation at once: the transaction-scoped advisory lock refuses the
  second, which reads nothing more and drives nothing.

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
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.config import settings
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.services import wiring_lag_sweep
from app.services.nats_consumer import handle_wiring_changed
from app.services.wiring_lag_sweep import LagSweepMemory, run_wiring_lag_sweep
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, select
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
        # Two processes: neither sees the other's in-process pass lock.
        with (
            _driver_stack(calls),
            patch.object(wiring_lag_sweep, "wiring_pass_running", return_value=False),
        ):
            first = asyncio.create_task(
                run_wiring_lag_sweep(
                    _factory(sessions),
                    client=_upstream([_entry(lab, 2)], first_requests),
                    reader=lab.reader(held),
                    memory=LagSweepMemory(),
                )
            )
            await asyncio.wait_for(held.entered.wait(), COORDINATION_TIMEOUT)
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
