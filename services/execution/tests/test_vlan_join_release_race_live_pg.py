"""Postgres-live proof that a join never records an ACTIVE membership, and a define never
records a switch, on a released VLAN allocation (issue #1413), the join side of the
release compare-and-swap of #1357.

The release (`vlan_service.release_allocation_if_orphaned`) matches its row only while it
is ACTIVE with no ACTIVE membership. Before #1413 nothing on the other side checked the
allocation, so a join still uncommitted when the release ran committed an ACTIVE
membership on a RELEASED allocation, and a switch appended to `defined_switch_ids` after
the release winner re-read the row was never undefined. Now:

  - a join takes the allocation row FOR SHARE while it is ACTIVE before its ACTIVE write
    and holds it to its commit, and the release takes the row FOR UPDATE before its
    guarded UPDATE, so exactly one of them wins, in both orders and whichever caller
    releases (the removal pass, or a release with no removal on that allocation, the
    shape of issue #1497's reservation-wide check). The loser of a join is failed for
    the build retry;
  - a define records its switch under the row lock and only while the allocation is
    ACTIVE; a define that lost to a release undoes its create_vlan; two defines of one
    allocation keep both switches; the release winner's trim removes only what it
    deleted from the list as it stands;
  - two joins of one allocation hold their share locks at once;
  - a retry's join that loses after its add_to_vlan landed, with its undo failing, keeps
    a row naming that number until a later retry removes the port from it; the row then
    becomes a pending join, and the next retry re-allocates and adds on the new number;
  - a failed join on an allocation the retry reads as released is re-resolved before
    its add_to_vlan, which names the fresh allocation's number.
  - two joins on one port, on connections whose plans yield the port's foreign ACTIVE
    rows in opposite orders, both finish: the frozen-holder park locks those rows in
    id order, where plan order deadlocks.
  - the terminal teardown (issue #2081) removes an own row's released number from a
    port only when no other membership holds that number live there: a row on a port
    where another reservation's ACTIVE membership on an ACTIVE allocation holds the
    number is released with no driver call, also when that membership was committed
    after the teardown read its rows and before its check.
  - the wiring_changed reconcile (issue #2092) settles a stale join the same way, with
    the check at the row's own step under its lock: a port where another reservation's
    ACTIVE membership on an ACTIVE allocation holds the row's number keeps it, also when
    that membership was committed after the reconcile read its rows; a row another pass
    holds a build claim on is parked with that claim cleared and no removal driven, also
    while the build's add is on the wire, which then ends undone; and the check reads
    the row under its lock, waiting for a claim being written.

The SQLite suites (test_l2_membership_service.py, test_nats_consumer_vlan_definitions.py,
test_wiring_retry_l2.py) pin each guard's predicate on one connection; here each party
is a real asyncio task on its own Postgres connection, and the overlap is staged by
events, never timing (docs/specs/TESTING.md, issue #1473): the holder is stopped inside
its transaction by a gated commit or a gated driver call, the other party is started
only then and is seen waiting on the row lock in pg_stat_activity (by its own
application_name) before the holder is let go, and the gate records whether it was
still holding when that happened. The join, define-against-release, and retry tests
assert the end-state invariant over their own rows: no ACTIVE membership on an
allocation that is not ACTIVE, and every switch create_vlan defined is either deleted
afterwards or still listed on an ACTIVE row.

Inventory, the template read, the driver load, the sandbox, cabling's fabric lookup, and
the intended-wires read are patched; everything from the ledger down is real.

Used ledger (issue #819 and docs/specs/TESTING.md): this suite runs in the gate's
`_gate-pg-live-tests` phase against the gate's already-migrated, already-used execution
schema. Every test runs on random reservation ids, seeds FOREIGN rows under another
random reservation (an ACTIVE allocation with an ACTIVE membership on the switch under
test, a RELEASED allocation, and a RELEASED membership row pointing at the allocation
under test), snapshots every vlan_assignments and l2_port_assignments row it does not
own before and after and asserts nothing changed, asserts it wrote no execution_runs row
for the foreign reservation, and deletes its own and its seeded rows in a finally. Every
FAILED row a test leaves has at least 1,000,000 attempts, far above the default retry cap
of 10, so the gate stack's own retry tick does not select it (the suite drives its one
retry through `_reattempt_l2_rows` directly). The fabric lookup answers a fresh fabric id
for every switch it was not told about, so no allocation already in the ledger reaches
this test's component.

Connections set search_path to the execution schema and a 5 s lock_timeout, so a party
that waits on a lock nobody releases fails in seconds.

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
from collections import defaultdict
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
from app.models.execution_run import ExecutionRun
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.vlan_assignment import VlanAssignment
from app.services import vlan_service
from app.services.l2_membership_service import (
    JOIN_LOST_ALLOCATION_RELEASED,
    record_l2_membership_active,
)
from app.services.nats_consumer import (
    _define_pending_for_allocations,
    _release_orphaned_allocations,
)
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tests._upstream_stub import StubUpstreamReader, always
from tests._wiring_state_row import give_state_row

_PG = pg_live_target()
PG_DSN = _PG.dsn


pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


EXECUTION_SCHEMA = "execution"
LOCK_TIMEOUT = "5s"
COORDINATION_TIMEOUT = 10
# Far above the default retry cap of 10: hides a FAILED row from the gate stack's tick.
HIDDEN_ATTEMPTS = 1_000_000


def _engine(application_name: str | None = None):
    settings = {"search_path": EXECUTION_SCHEMA, "lock_timeout": LOCK_TIMEOUT}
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
    """Engines whose backends carry their own application_name, so a lock poll counts
    only the party it asks about. Disposed after the test."""
    engines: list = []

    def _make(role: str):
        name = f"herd-test-1413-{role}-{uuid.uuid4().hex[:10]}"
        engine = _engine(name)
        engines.append(engine)
        return engine, name

    yield _make
    for engine in engines:
        await engine.dispose()


def _session_ctx(maker):
    """A get_db_session factory: every session it opens checks out its own connection."""

    class _Ctx:
        async def __aenter__(self):
            self._session = maker()
            return self._session

        async def __aexit__(self, *args):
            await self._session.close()

    return lambda: _Ctx()


class _CommitGate:
    """Stops the FIRST commit of the sessions a gated maker opens, before the commit:
    the holder is then inside its transaction with its row locks held. With
    `flush_first` its pending ORM writes are sent first; without it they are not, so a
    holder that read the row FOR UPDATE holds only that lock (the window between a
    locked read and its write). `returned` turns true only once that commit returned."""

    def __init__(self, flush_first: bool = True):
        self.inside = asyncio.Event()
        self.proceed = asyncio.Event()
        self.flush_first = flush_first
        self.used = False
        self.returned = False


def _gated_maker(engine, gate: _CommitGate):
    class _GatedSession(AsyncSession):
        async def commit(self):
            if gate.used:
                return await super().commit()
            gate.used = True
            if gate.flush_first:
                await self.flush()
            gate.inside.set()
            await asyncio.wait_for(gate.proceed.wait(), COORDINATION_TIMEOUT)
            await super().commit()
            gate.returned = True

    return async_sessionmaker(engine, class_=_GatedSession, expire_on_commit=False)


DRIVER_ID = str(uuid.uuid4())
TEMPLATE_DATA = {"id": "tmpl-live", "name": "L2 Template", "sections": []}
SUCCESS_RESULT = {"success": True, "output": {"result": True}, "error": None, "duration_ms": 1}


def _create_result(created: bool) -> dict:
    """A successful create_vlan run answering `created` (issue #1769)."""
    output = {"result": True, "created": created}
    return {"success": True, "output": output, "error": None, "duration_ms": 1}


def _device(device_id: str, ctype: str) -> dict:
    return {
        "id": device_id,
        "name": "live-pg",
        "template_id": "tmpl-live",
        "driver_id": DRIVER_ID,
        "driver_sha256": "sha256abc",
        "driver_filename": "driver.zip",
        "connection_type": ctype,
        "field_data": {"ip": "10.0.0.1"},
    }


class _Harness:
    """Own and foreign ids for one test, the patched seams and the stub reader, and the
    call record.

    `block` names one (action, switch) driver call that blocks in its worker thread until
    `unblock` is set; `blocked` is set when it starts and `block_returned` once it is
    about to return."""

    def __init__(self, n_switches: int = 2):
        self.reservation = uuid.uuid4()
        self.foreign = uuid.uuid4()
        self.fabric = uuid.uuid4()
        self.switches = sorted(str(uuid.uuid4()) for _ in range(n_switches))
        self.dut = str(uuid.uuid4())
        self.calls: list[tuple[str, str, int | None]] = []
        self._lock = threading.Lock()
        self.block: tuple[str, str] | None = None
        self.blocked = threading.Event()
        self.unblock = threading.Event()
        self.block_returned = False
        # Driver actions that answer a failure (every attempt) while listed here.
        self.fail: set[str] = set()
        # Switches whose create_vlan answers that the VLAN was already there (issue
        # #1769); every other switch's create answers that it created the VLAN.
        self.present: set[str] = set()
        self._fabrics: dict[str, uuid.UUID] = defaultdict(uuid.uuid4)
        for sid in self.switches:
            self._fabrics[sid] = self.fabric
        self._wires: list[dict] = []

    def _execute(self, driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        switch = context.get("HERD_device_id")
        with self._lock:
            self.calls.append((action, switch, mk.get("vlan_id")))
        if self.block == (action, switch):
            self.blocked.set()
            self.unblock.wait(COORDINATION_TIMEOUT)
            self.block_returned = True
        if action in self.fail:
            return {"success": False, "output": None, "error": "boom", "duration_ms": 1}
        if action == "create_vlan":
            return _create_result(switch not in self.present)
        return SUCCESS_RESULT

    async def _fetch_device(self, device_id, client=None):
        did = str(device_id)
        return _device(did, "Layer 2 Switch" if did in self.switches else "Server")

    async def _fetch_fabric(self, device_id):
        return self._fabrics[str(device_id)]

    def reader(self):
        """A new stub reader for this harness's switches and template, and the fork wires
        the latest `patches(wires=...)` named."""
        return StubUpstreamReader(
            devices=self._fetch_device,
            templates=always(TEMPLATE_DATA),
            fork_intents=always(self._wires),
        )

    def patches(self, wires=None):
        self._wires = wires or []
        stack = ExitStack()
        stack.enter_context(
            patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/d"))
        )
        stack.enter_context(
            patch("app.services.driver_sandbox.execute_driver_method", side_effect=self._execute)
        )
        stack.enter_context(
            patch(
                "app.services.vlan_service.fetch_fabric_id",
                new=AsyncMock(side_effect=self._fetch_fabric),
            )
        )
        return stack

    def of(self, action: str) -> list[tuple[str, int | None]]:
        return [(sid, vlan) for a, sid, vlan in self.calls if a == action]


async def _free_vlan_numbers(session_factory, count: int) -> list[int]:
    """Numbers no ACTIVE row in the ledger holds, so a test never meets a same-number
    rival it did not seed."""
    async with session_factory() as s:
        held = set(
            (
                await s.execute(
                    select(VlanAssignment.vlan_id).where(VlanAssignment.status == "ACTIVE")
                )
            )
            .scalars()
            .all()
        )
    free = [n for n in range(4094, 1, -1) if n not in held]
    return free[:count]


async def _seed(
    session_factory, h: _Harness, vlan_id: int, *, scope, defined, created=None, status="ACTIVE"
):
    """The allocation under test (no ACTIVE member) plus the foreign rows, committed.
    `created` (issue #1769) defaults to every switch in `defined`."""
    async with session_factory() as s:
        mine = VlanAssignment(
            reservation_id=h.reservation,
            fabric_id=h.fabric,
            vlan_id=vlan_id,
            switch_device_ids=list(scope),
            defined_switch_ids=list(defined),
            created_switch_ids=list(defined if created is None else created),
            status=status,
        )
        rival = VlanAssignment(
            reservation_id=h.foreign,
            fabric_id=uuid.uuid4(),
            vlan_id=vlan_id,
            switch_device_ids=[str(uuid.uuid4())],
            defined_switch_ids=[],
            status="ACTIVE",
        )
        old = VlanAssignment(
            reservation_id=h.foreign,
            fabric_id=h.fabric,
            vlan_id=vlan_id,
            switch_device_ids=list(h.switches),
            defined_switch_ids=[],
            status="RELEASED",
        )
        s.add_all([mine, rival, old])
        await s.flush()
        s.add_all(
            [
                # Another reservation's live member on the switch under test, in its own
                # allocation: neither holds nor is touched by the allocation under test.
                L2PortAssignment(
                    reservation_id=h.foreign,
                    vlan_assignment_id=rival.id,
                    switch_device_id=uuid.UUID(h.switches[0]),
                    port="9/9/1",
                    intended="ACTIVE",
                    status="ACTIVE",
                ),
                L2PortAssignment(
                    reservation_id=h.foreign,
                    vlan_assignment_id=mine.id,
                    switch_device_id=uuid.UUID(h.switches[0]),
                    port="9/9/2",
                    intended="RELEASED",
                    status="RELEASED",
                ),
            ]
        )
        await s.commit()
        return mine.id


async def _seed_failed_join(session_factory, h: _Harness, allocation_id, port: str, reason: str):
    async with session_factory() as s:
        row = L2PortAssignment(
            reservation_id=h.reservation,
            vlan_assignment_id=allocation_id,
            switch_device_id=uuid.UUID(h.switches[0]),
            port=port,
            intended="ACTIVE",
            status="FAILED",
            attempts=HIDDEN_ATTEMPTS,
            last_error=reason,
        )
        s.add(row)
        await s.commit()
        return row.id


async def _foreign_snapshot(session_factory, h: _Harness):
    async with session_factory() as s:
        allocations = (
            await s.execute(
                select(
                    VlanAssignment.id,
                    VlanAssignment.reservation_id,
                    VlanAssignment.status,
                    VlanAssignment.vlan_id,
                    VlanAssignment.released_at,
                    VlanAssignment.switch_device_ids,
                    VlanAssignment.defined_switch_ids,
                    VlanAssignment.created_switch_ids,
                ).where(VlanAssignment.reservation_id != h.reservation)
            )
        ).all()
        memberships = (
            await s.execute(
                select(
                    L2PortAssignment.id,
                    L2PortAssignment.reservation_id,
                    L2PortAssignment.vlan_assignment_id,
                    L2PortAssignment.status,
                    L2PortAssignment.intended,
                    L2PortAssignment.attempts,
                    L2PortAssignment.last_error,
                    L2PortAssignment.released_at,
                    L2PortAssignment.claimed_until,
                ).where(L2PortAssignment.reservation_id != h.reservation)
            )
        ).all()
    return sorted(map(tuple, allocations), key=str), sorted(map(tuple, memberships), key=str)


async def _own_allocations(session_factory, h: _Harness) -> dict:
    async with session_factory() as s:
        rows = (
            (
                await s.execute(
                    select(VlanAssignment).where(VlanAssignment.reservation_id == h.reservation)
                )
            )
            .scalars()
            .all()
        )
    return {r.id: r for r in rows}


async def _own_memberships(session_factory, h: _Harness) -> list:
    async with session_factory() as s:
        return list(
            (
                await s.execute(
                    select(L2PortAssignment).where(L2PortAssignment.reservation_id == h.reservation)
                )
            )
            .scalars()
            .all()
        )


async def _assert_invariants(session_factory, h: _Harness, before):
    """No own ACTIVE membership on an allocation that is not ACTIVE; every create_vlan
    the test drove that created the VLAN is followed by a delete_vlan of the same switch
    and number, or the switch is listed as created on an ACTIVE own allocation holding
    that number; no create_vlan that found the VLAN already there (issue #1769) is ever
    followed by a delete_vlan of it; foreign rows are unchanged and no foreign execution
    run was written."""
    allocations = await _own_allocations(session_factory, h)
    for m in await _own_memberships(session_factory, h):
        if m.status == "ACTIVE":
            alloc = allocations.get(m.vlan_assignment_id)
            assert alloc is not None and alloc.status == "ACTIVE", (
                f"ACTIVE membership {m.id} on an allocation that is not ACTIVE"
            )
    for index, (action, switch, vlan) in enumerate(h.calls):
        if action != "create_vlan":
            continue
        deleted_later = ("delete_vlan", switch, vlan) in h.calls[index + 1 :]
        if switch in h.present:
            assert not deleted_later, f"VLAN {vlan} deleted from {switch}, where it was before"
            continue
        still_listed = any(
            a.status == "ACTIVE" and a.vlan_id == vlan and switch in a.created_switch_ids
            for a in allocations.values()
        )
        assert deleted_later or still_listed, f"orphan definition of VLAN {vlan} on {switch}"
    assert await _foreign_snapshot(session_factory, h) == before
    async with session_factory() as s:
        foreign_runs = (
            await s.execute(select(ExecutionRun.id).where(ExecutionRun.reservation_id == h.foreign))
        ).all()
    assert foreign_runs == []


async def _cleanup(session_factory, h: _Harness):
    ids = [h.reservation, h.foreign]
    async with session_factory() as s:
        await s.execute(delete(L2PortAssignment).where(L2PortAssignment.reservation_id.in_(ids)))
        await s.execute(delete(VlanAssignment).where(VlanAssignment.reservation_id.in_(ids)))
        await s.execute(delete(ExecutionRun).where(ExecutionRun.reservation_id.in_(ids)))
        await s.execute(
            delete(ReservationWiringState).where(ReservationWiringState.reservation_id.in_(ids))
        )
        await s.commit()


async def _waiting_on_lock(pg_engine, application_name: str) -> int:
    async with pg_engine.connect() as conn:
        return (
            await conn.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE wait_event_type = 'Lock' AND datname = current_database() "
                    "AND application_name = :app"
                ),
                {"app": application_name},
            )
        ).scalar_one()


async def _seen_waiting(pg_engine, application_name: str, task: asyncio.Task) -> bool:
    """True once the party tagged `application_name` waits on a lock; False when its
    task finished without ever being seen waiting. Bounded."""
    for _ in range(int(COORDINATION_TIMEOUT / 0.02)):
        if await _waiting_on_lock(pg_engine, application_name) >= 1:
            return True
        if task.done():
            return False
        await asyncio.sleep(0.02)
    pytest.fail(f"{application_name} neither waited on a lock nor finished")


def _releaser(caller: str, maker, allocation_id, outcomes: list, *, reader):
    """The release under test as a coroutine: the removal pass (WIRE-VLAN-4), on
    `reader`, or the compare-and-swap called alone with no removal on the allocation
    (the shape of the reservation-wide check of issue #1497)."""
    real = vlan_service.release_allocation_if_orphaned

    if caller == "removal_pass":

        async def _recorded(db, va_id, **kwargs):
            won = await real(db, va_id, **kwargs)
            outcomes.append(won)
            return won

        async def _run():
            with patch("app.services.vlan_service.release_allocation_if_orphaned", new=_recorded):
                await _release_orphaned_allocations([allocation_id], _session_ctx(maker), reader)

        return _run()

    async def _direct():
        async with maker() as s:
            outcomes.append(await real(s, allocation_id))

    return _direct()


class _Pending:
    """The gates, harness blocks, tasks, and sessions one test starts. `settle` (run in
    every test's finally, before the cleanup) lets every gate and block go, waits for
    the tasks, and closes the sessions, so a test that fails part way never leaves a
    transaction holding the rows its cleanup deletes."""

    def __init__(self):
        self.gates: list[_CommitGate] = []
        self.harnesses: list[_Harness] = []
        self.tasks: list[asyncio.Task] = []
        self.sessions: list[AsyncSession] = []

    def gate(self, flush_first: bool = True) -> _CommitGate:
        gate = _CommitGate(flush_first)
        self.gates.append(gate)
        return gate

    def task(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        return task

    def session(self, maker) -> AsyncSession:
        session = maker()
        self.sessions.append(session)
        return session

    async def settle(self):
        for gate in self.gates:
            gate.proceed.set()
        for h in self.harnesses:
            h.unblock.set()
        if self.tasks:
            await asyncio.wait(self.tasks, timeout=COORDINATION_TIMEOUT)
        for task in self.tasks:
            if task.done() and not task.cancelled():
                task.exception()
        for session in self.sessions:
            await session.close()


@pytest.fixture
def pending():
    return _Pending()


@pytest.mark.parametrize("caller", ["removal_pass", "no_removal"])
async def test_a_join_holding_its_lock_makes_the_release_wait_and_lose(
    session_factory, pg_engine, tagged, pending, caller
):
    """The join first: it holds the allocation FOR SHARE with its ACTIVE membership
    sent and uncommitted; the release arrives, waits on the row lock, and once the join
    commits its UPDATE sees the member and matches nothing."""
    h = _Harness()
    (vlan_id,) = await _free_vlan_numbers(session_factory, 1)
    try:
        alloc = await _seed(session_factory, h, vlan_id, scope=h.switches, defined=h.switches)
        await give_state_row(session_factory, h.reservation)
        before = await _foreign_snapshot(session_factory, h)
        gate = pending.gate()
        join_engine, _ = tagged("join")
        release_engine, release_app = tagged("release")
        outcomes: list[bool] = []
        with h.patches():
            js = pending.session(_gated_maker(join_engine, gate))
            join = pending.task(
                record_l2_membership_active(
                    js, h.reservation, alloc, uuid.UUID(h.switches[0]), "0/0/1"
                )
            )
            await asyncio.wait_for(gate.inside.wait(), COORDINATION_TIMEOUT)
            release = pending.task(
                _releaser(
                    caller,
                    async_sessionmaker(release_engine, expire_on_commit=False),
                    alloc,
                    outcomes,
                    reader=h.reader(),
                )
            )
            waited = await _seen_waiting(pg_engine, release_app, release)
            join_was_holding = not gate.returned
            gate.proceed.set()
            row = await asyncio.wait_for(join, COORDINATION_TIMEOUT)
            await asyncio.wait_for(release, COORDINATION_TIMEOUT)

        assert join_was_holding
        assert waited, "the release must wait on the join's lock"
        assert outcomes == [False]
        assert (row.status, row.vlan_assignment_id) == ("ACTIVE", alloc)
        assert (await _own_allocations(session_factory, h))[alloc].status == "ACTIVE"
        assert h.of("delete_vlan") == []
        await _assert_invariants(session_factory, h, before)
    finally:
        await pending.settle()
        await _cleanup(session_factory, h)


async def test_two_joins_of_one_allocation_do_not_wait_for_each_other(
    session_factory, tagged, pending
):
    """The join's lock is a share lock: while one join holds it uncommitted, a second
    join of the same allocation records its membership without waiting."""
    h = _Harness()
    (vlan_id,) = await _free_vlan_numbers(session_factory, 1)
    try:
        alloc = await _seed(session_factory, h, vlan_id, scope=h.switches, defined=h.switches)
        await give_state_row(session_factory, h.reservation)
        before = await _foreign_snapshot(session_factory, h)
        gate = pending.gate()
        first_engine, _ = tagged("join-a")
        second_engine, _ = tagged("join-b")
        switch = uuid.UUID(h.switches[0])
        first = pending.session(_gated_maker(first_engine, gate))
        holder = pending.task(
            record_l2_membership_active(first, h.reservation, alloc, switch, "0/0/1")
        )
        await asyncio.wait_for(gate.inside.wait(), COORDINATION_TIMEOUT)
        second = pending.session(async_sessionmaker(second_engine, expire_on_commit=False))
        row_b = await asyncio.wait_for(
            record_l2_membership_active(second, h.reservation, alloc, switch, "0/0/2"),
            COORDINATION_TIMEOUT,
        )
        holder_was_holding = not gate.returned
        gate.proceed.set()
        row_a = await asyncio.wait_for(holder, COORDINATION_TIMEOUT)

        assert holder_was_holding, "the second join finished while the first held its lock"
        assert (row_a.status, row_b.status) == ("ACTIVE", "ACTIVE")
        await _assert_invariants(session_factory, h, before)
    finally:
        await pending.settle()
        await _cleanup(session_factory, h)


@pytest.mark.parametrize("caller", ["removal_pass", "no_removal"])
async def test_a_release_holding_its_lock_makes_the_join_wait_and_lose(
    session_factory, pg_engine, tagged, pending, caller
):
    """The release first: it has run its guarded UPDATE and holds the row, uncommitted;
    the join arrives, waits on the row lock, then finds the row RELEASED and fails its
    row for the build retry instead of committing an ACTIVE membership. The port's
    FAILED row still names an older, RELEASED allocation (a retried join the retry
    re-resolved, WIRE-RETRY-8), so it does not hold the allocation under test
    (WIRE-VLAN-4), and the failure write moves it there."""
    h = _Harness()
    vlan_id, older_vlan = await _free_vlan_numbers(session_factory, 2)
    try:
        alloc = await _seed(session_factory, h, vlan_id, scope=h.switches, defined=h.switches)
        older = await _seed(
            session_factory, h, older_vlan, scope=h.switches, defined=[], status="RELEASED"
        )
        prior = await _seed_failed_join(session_factory, h, older, "0/0/1", "boom")
        before = await _foreign_snapshot(session_factory, h)
        gate = pending.gate()
        join_engine, join_app = tagged("join")
        release_engine, _ = tagged("release")
        outcomes: list[bool] = []
        with h.patches():
            release = pending.task(
                _releaser(
                    caller, _gated_maker(release_engine, gate), alloc, outcomes, reader=h.reader()
                )
            )
            await asyncio.wait_for(gate.inside.wait(), COORDINATION_TIMEOUT)
            js = pending.session(async_sessionmaker(join_engine, expire_on_commit=False))
            join = pending.task(
                record_l2_membership_active(
                    js, h.reservation, alloc, uuid.UUID(h.switches[0]), "0/0/1"
                )
            )
            waited = await _seen_waiting(pg_engine, join_app, join)
            release_was_holding = not gate.returned
            gate.proceed.set()
            row = await asyncio.wait_for(join, COORDINATION_TIMEOUT)
            await asyncio.wait_for(release, COORDINATION_TIMEOUT)

        assert release_was_holding
        assert waited, "the join must wait on the release's lock"
        assert outcomes == [True]
        assert row.id == prior
        assert (row.status, row.intended, row.vlan_assignment_id) == ("FAILED", "ACTIVE", alloc)
        assert (row.last_error, row.attempts) == (
            JOIN_LOST_ALLOCATION_RELEASED,
            HIDDEN_ATTEMPTS + 1,
        )
        assert (await _own_allocations(session_factory, h))[alloc].status == "RELEASED"
        if caller == "removal_pass":
            assert sorted(h.of("delete_vlan")) == sorted((s, vlan_id) for s in h.switches)
        await _assert_invariants(session_factory, h, before)
    finally:
        await pending.settle()
        await _cleanup(session_factory, h)


async def test_a_define_whose_create_ran_across_a_release_is_undone(session_factory, pending):
    """The release pass runs to completion while a define's create_vlan is in flight on
    a switch not yet listed: the winner deletes what it read, the define's guarded append
    is refused, and the define deletes its own create, so no definition is orphaned."""
    h = _Harness()
    pending.harnesses.append(h)
    (vlan_id,) = await _free_vlan_numbers(session_factory, 1)
    defined, not_yet = h.switches[0], h.switches[1]
    try:
        alloc = await _seed(session_factory, h, vlan_id, scope=h.switches, defined=[defined])
        before = await _foreign_snapshot(session_factory, h)
        h.block = ("create_vlan", not_yet)
        get_db = _session_ctx(session_factory)
        with h.patches():
            define = pending.task(_define_pending_for_allocations({alloc}, h.reader(), get_db))
            assert await asyncio.to_thread(h.blocked.wait, COORDINATION_TIMEOUT)
            await _release_orphaned_allocations([alloc], get_db, h.reader())
            define_was_creating = not h.block_returned
            h.unblock.set()
            failures = await asyncio.wait_for(define, COORDINATION_TIMEOUT)

        assert define_was_creating
        assert failures == {not_yet: (0, JOIN_LOST_ALLOCATION_RELEASED)}
        assert h.of("delete_vlan") == [(defined, vlan_id), (not_yet, vlan_id)]
        row = (await _own_allocations(session_factory, h))[alloc]
        assert (row.status, row.defined_switch_ids) == ("RELEASED", [])
        await _assert_invariants(session_factory, h, before)
    finally:
        await pending.settle()
        await _cleanup(session_factory, h)


async def test_a_define_holding_its_append_makes_the_release_wait_and_delete_it(
    session_factory, pg_engine, tagged, pending
):
    """The define's append has read the row FOR UPDATE and not yet written when the
    release arrives: the release waits, then releases the row as the define left it,
    so its deletes include the switch just defined."""
    h = _Harness()
    (vlan_id,) = await _free_vlan_numbers(session_factory, 1)
    defined, not_yet = h.switches[0], h.switches[1]
    try:
        alloc = await _seed(session_factory, h, vlan_id, scope=h.switches, defined=[defined])
        before = await _foreign_snapshot(session_factory, h)
        gate = pending.gate(flush_first=False)
        define_engine, _ = tagged("define")
        gated = _gated_maker(define_engine, gate)
        release_engine, release_app = tagged("release")
        outcomes: list[bool] = []
        real_record = vlan_service.record_allocation_defined

        async def _gated_record(_db, allocation_id, switch_id, **kwargs):
            # Only the append runs on the gated session: the define's other commits (its
            # execution run rows) are not held.
            return await real_record(pending.session(gated), allocation_id, switch_id, **kwargs)

        with (
            h.patches(),
            patch("app.services.vlan_service.record_allocation_defined", new=_gated_record),
        ):
            define = pending.task(
                _define_pending_for_allocations({alloc}, h.reader(), _session_ctx(session_factory))
            )
            await asyncio.wait_for(gate.inside.wait(), COORDINATION_TIMEOUT)
            release = pending.task(
                _releaser(
                    "removal_pass",
                    async_sessionmaker(release_engine, expire_on_commit=False),
                    alloc,
                    outcomes,
                    reader=h.reader(),
                )
            )
            waited = await _seen_waiting(pg_engine, release_app, release)
            define_was_holding = not gate.returned
            gate.proceed.set()
            failures = await asyncio.wait_for(define, COORDINATION_TIMEOUT)
            await asyncio.wait_for(release, COORDINATION_TIMEOUT)

        assert define_was_holding
        assert waited, "the release must wait on the define's lock"
        assert failures == {}
        assert outcomes == [True]
        assert sorted(h.of("delete_vlan")) == sorted([(defined, vlan_id), (not_yet, vlan_id)])
        row = (await _own_allocations(session_factory, h))[alloc]
        assert (row.status, row.defined_switch_ids) == ("RELEASED", [])
        await _assert_invariants(session_factory, h, before)
    finally:
        await pending.settle()
        await _cleanup(session_factory, h)


async def test_a_define_and_a_trim_during_the_winners_deletes(session_factory, pending):
    """While the release winner is inside its delete loop: a guarded define of another
    switch is refused (the row is RELEASED), and a switch listed by a writer outside the
    guard (a replica on the code before #1413 during a rolling deploy) survives the
    winner's trim, which removes only the switch it deleted."""
    h = _Harness(n_switches=3)
    pending.harnesses.append(h)
    (vlan_id,) = await _free_vlan_numbers(session_factory, 1)
    deleted, refused, outside = h.switches
    try:
        alloc = await _seed(session_factory, h, vlan_id, scope=[deleted], defined=[deleted])
        before = await _foreign_snapshot(session_factory, h)
        h.block = ("delete_vlan", deleted)
        with h.patches():
            release = pending.task(
                _release_orphaned_allocations([alloc], _session_ctx(session_factory), h.reader())
            )
            assert await asyncio.to_thread(h.blocked.wait, COORDINATION_TIMEOUT)
            async with session_factory() as s:
                recorded = await vlan_service.record_allocation_defined(
                    s, alloc, refused, created=True
                )
            async with session_factory() as s:
                await s.execute(
                    update(VlanAssignment)
                    .where(VlanAssignment.id == alloc)
                    .values(
                        defined_switch_ids=[deleted, outside],
                        created_switch_ids=[deleted, outside],
                    )
                )
                await s.commit()
            winner_was_deleting = not h.block_returned
            h.unblock.set()
            await asyncio.wait_for(release, COORDINATION_TIMEOUT)

        assert winner_was_deleting
        assert recorded is False
        row = (await _own_allocations(session_factory, h))[alloc]
        assert (row.status, row.defined_switch_ids) == ("RELEASED", [outside])
        assert row.created_switch_ids == [outside]
        assert await _foreign_snapshot(session_factory, h) == before
    finally:
        await pending.settle()
        await _cleanup(session_factory, h)


async def test_the_trim_reads_and_writes_in_one_critical_section(
    session_factory, pg_engine, tagged, pending
):
    """The trim has read the released row FOR UPDATE and not yet written when another
    writer appends a switch in one statement: the writer waits, and appends to the list
    the trim wrote, so neither change is lost."""
    h = _Harness(n_switches=2)
    (vlan_id,) = await _free_vlan_numbers(session_factory, 1)
    deleted, outside = h.switches
    try:
        alloc = await _seed(
            session_factory, h, vlan_id, scope=[deleted], defined=[deleted], status="RELEASED"
        )
        before = await _foreign_snapshot(session_factory, h)
        gate = pending.gate(flush_first=False)
        trim_engine, _ = tagged("trim")
        writer_engine, writer_app = tagged("writer")
        ts = pending.session(_gated_maker(trim_engine, gate))
        trim = pending.task(vlan_service.trim_allocation_definitions(ts, alloc, [deleted]))
        await asyncio.wait_for(gate.inside.wait(), COORDINATION_TIMEOUT)

        async def _append():
            async with writer_engine.connect() as conn:
                await conn.execute(
                    text(
                        "UPDATE vlan_assignments SET defined_switch_ids = "
                        "(defined_switch_ids::jsonb || jsonb_build_array(CAST(:sid AS text)))"
                        "::json WHERE id = :id"
                    ),
                    {"sid": outside, "id": alloc},
                )
                await conn.commit()

        writer = pending.task(_append())
        waited = await _seen_waiting(pg_engine, writer_app, writer)
        trim_was_holding = not gate.returned
        gate.proceed.set()
        await asyncio.wait_for(asyncio.gather(trim, writer), COORDINATION_TIMEOUT)

        assert trim_was_holding
        assert waited, "the writer must wait on the trim's lock"
        row = (await _own_allocations(session_factory, h))[alloc]
        assert row.defined_switch_ids == [outside]
        assert await _foreign_snapshot(session_factory, h) == before
    finally:
        await pending.settle()
        await _cleanup(session_factory, h)


async def test_two_defines_of_one_allocation_keep_both_switches(
    session_factory, pg_engine, tagged, pending
):
    """One define has read the row FOR UPDATE and not yet written; the other waits on
    the row lock and then appends to the list as the first left it."""
    h = _Harness()
    (vlan_id,) = await _free_vlan_numbers(session_factory, 1)
    first, second = h.switches
    try:
        alloc = await _seed(session_factory, h, vlan_id, scope=h.switches, defined=[])
        before = await _foreign_snapshot(session_factory, h)
        gate = pending.gate(flush_first=False)
        first_engine, _ = tagged("define-a")
        second_engine, second_app = tagged("define-b")
        a = pending.session(_gated_maker(first_engine, gate))
        holder = pending.task(vlan_service.record_allocation_defined(a, alloc, first, created=True))
        await asyncio.wait_for(gate.inside.wait(), COORDINATION_TIMEOUT)
        b = pending.session(async_sessionmaker(second_engine, expire_on_commit=False))
        other = pending.task(vlan_service.record_allocation_defined(b, alloc, second, created=True))
        waited = await _seen_waiting(pg_engine, second_app, other)
        holder_was_holding = not gate.returned
        gate.proceed.set()
        results = await asyncio.wait_for(asyncio.gather(holder, other), COORDINATION_TIMEOUT)

        assert holder_was_holding
        assert waited, "the second define must wait on the first one's lock"
        assert results == [True, True]
        row = (await _own_allocations(session_factory, h))[alloc]
        assert row.defined_switch_ids == sorted([first, second])
        assert await _foreign_snapshot(session_factory, h) == before
    finally:
        await pending.settle()
        await _cleanup(session_factory, h)


@pytest.mark.parametrize("holder_created", [True, False], ids=["created_first", "present_first"])
async def test_two_defines_of_one_switch_keep_it_created_whichever_records_first(
    session_factory, pg_engine, tagged, pending, holder_created
):
    """Two define passes of one allocation both drove create_vlan on the same switch:
    one created the VLAN and the other then found it present (issue #1769). One has read
    the row FOR UPDATE and not yet written; the other waits on the row lock and then
    records on the row as the first left it. Whichever records first, the switch is
    listed once as defined and once as created: an "already present" record never
    removes a "created" one."""
    h = _Harness(n_switches=1)
    (vlan_id,) = await _free_vlan_numbers(session_factory, 1)
    (switch,) = h.switches
    try:
        alloc = await _seed(session_factory, h, vlan_id, scope=h.switches, defined=[])
        before = await _foreign_snapshot(session_factory, h)
        gate = pending.gate(flush_first=False)
        first_engine, _ = tagged("define-a")
        second_engine, second_app = tagged("define-b")
        a = pending.session(_gated_maker(first_engine, gate))
        holder = pending.task(
            vlan_service.record_allocation_defined(a, alloc, switch, created=holder_created)
        )
        await asyncio.wait_for(gate.inside.wait(), COORDINATION_TIMEOUT)
        b = pending.session(async_sessionmaker(second_engine, expire_on_commit=False))
        other = pending.task(
            vlan_service.record_allocation_defined(b, alloc, switch, created=not holder_created)
        )
        waited = await _seen_waiting(pg_engine, second_app, other)
        holder_was_holding = not gate.returned
        gate.proceed.set()
        results = await asyncio.wait_for(asyncio.gather(holder, other), COORDINATION_TIMEOUT)

        assert holder_was_holding
        assert waited, "the second define must wait on the first one's lock"
        assert results == [True, True]
        row = (await _own_allocations(session_factory, h))[alloc]
        assert (row.defined_switch_ids, row.created_switch_ids) == ([switch], [switch])
        assert await _foreign_snapshot(session_factory, h) == before
    finally:
        await pending.settle()
        await _cleanup(session_factory, h)


async def test_a_release_waiting_on_a_define_that_found_the_vlan_present_leaves_it(
    session_factory, pg_engine, tagged, pending
):
    """As test_a_define_holding_its_append_makes_the_release_wait_and_delete_it, but the
    switch being defined answered that the VLAN was already there (issue #1769): the
    release waits for the define's append, releases the row as the define left it, and
    deletes the VLAN only from the switch HERD created it on. The other switch keeps its
    VLAN and stays listed as defined, not created."""
    h = _Harness()
    (vlan_id,) = await _free_vlan_numbers(session_factory, 1)
    created, present = h.switches[0], h.switches[1]
    h.present = {present}
    try:
        alloc = await _seed(session_factory, h, vlan_id, scope=h.switches, defined=[created])
        before = await _foreign_snapshot(session_factory, h)
        gate = pending.gate(flush_first=False)
        define_engine, _ = tagged("define")
        gated = _gated_maker(define_engine, gate)
        release_engine, release_app = tagged("release")
        outcomes: list[bool] = []
        real_record = vlan_service.record_allocation_defined

        async def _gated_record(_db, allocation_id, switch_id, **kwargs):
            return await real_record(pending.session(gated), allocation_id, switch_id, **kwargs)

        with (
            h.patches(),
            patch("app.services.vlan_service.record_allocation_defined", new=_gated_record),
        ):
            define = pending.task(
                _define_pending_for_allocations({alloc}, h.reader(), _session_ctx(session_factory))
            )
            await asyncio.wait_for(gate.inside.wait(), COORDINATION_TIMEOUT)
            release = pending.task(
                _releaser(
                    "removal_pass",
                    async_sessionmaker(release_engine, expire_on_commit=False),
                    alloc,
                    outcomes,
                    reader=h.reader(),
                )
            )
            waited = await _seen_waiting(pg_engine, release_app, release)
            define_was_holding = not gate.returned
            gate.proceed.set()
            failures = await asyncio.wait_for(define, COORDINATION_TIMEOUT)
            await asyncio.wait_for(release, COORDINATION_TIMEOUT)

        assert define_was_holding
        assert waited, "the release must wait on the define's lock"
        assert failures == {}
        assert outcomes == [True]
        assert h.of("create_vlan") == [(present, vlan_id)]
        assert h.of("delete_vlan") == [(created, vlan_id)]
        row = (await _own_allocations(session_factory, h))[alloc]
        assert (row.status, row.defined_switch_ids, row.created_switch_ids) == (
            "RELEASED",
            [present],
            [],
        )
        await _assert_invariants(session_factory, h, before)
    finally:
        await pending.settle()
        await _cleanup(session_factory, h)


async def test_the_retry_of_a_failed_join_on_a_released_allocation_drives_a_fresh_one(
    session_factory,
):
    """The row a lost join leaves, on an allocation released since: the retry resolves
    a fresh ACTIVE allocation before its driver call, add_to_vlan names that number and
    never the released one, and the row ends ACTIVE on the fresh allocation."""
    from app.services.vlan_service import _derive_vlan_id
    from app.services.wiring_retry_service import _reattempt_l2_rows

    h = _Harness(n_switches=1)
    # Not the reservation's preferred number, which the fresh allocation takes.
    preferred = _derive_vlan_id(str(h.reservation))
    released_vlan = next(n for n in await _free_vlan_numbers(session_factory, 2) if n != preferred)
    switch = h.switches[0]
    wires = [
        {
            "device_a_id": h.dut,
            "port_a": "eth0",
            "device_b_id": switch,
            "port_b": "0/0/1",
            "layer": "L1",
            "physical_connection_id": None,
            "edge_key": None,
        }
    ]
    try:
        released = await _seed(
            session_factory, h, released_vlan, scope=[switch], defined=[], status="RELEASED"
        )
        rid = await _seed_failed_join(
            session_factory, h, released, "0/0/1", JOIN_LOST_ALLOCATION_RELEASED
        )
        before = await _foreign_snapshot(session_factory, h)
        async with session_factory() as s:
            rows = list(
                (await s.execute(select(L2PortAssignment).where(L2PortAssignment.id == rid)))
                .scalars()
                .all()
            )
        with h.patches(wires=wires):
            outcomes = await _reattempt_l2_rows(rows, _session_ctx(session_factory), ctx=h.reader())

        allocations = await _own_allocations(session_factory, h)
        (fresh,) = [a for a in allocations.values() if a.status == "ACTIVE"]
        assert fresh.id != released and fresh.vlan_id != released_vlan
        assert h.of("add_to_vlan") == [(switch, fresh.vlan_id)]
        (row,) = await _own_memberships(session_factory, h)
        assert (row.id, row.status, row.vlan_assignment_id) == (rid, "ACTIVE", fresh.id)
        assert [o["outcome"] for o in outcomes] == ["reconnected"]
        await _assert_invariants(session_factory, h, before)
    finally:
        await _cleanup(session_factory, h)


async def _own_row(session_factory, row_id):
    async with session_factory() as s:
        return await s.get(L2PortAssignment, row_id)


async def _assert_number_tracked(session_factory, h: _Harness, allocation_id):
    """Some own row that is not RELEASED names the released allocation, so its number
    stays tracked, and no own ACTIVE membership sits on an allocation not ACTIVE."""
    rows = await _own_memberships(session_factory, h)
    assert any(r.vlan_assignment_id == allocation_id and r.status != "RELEASED" for r in rows)
    allocations = await _own_allocations(session_factory, h)
    for r in rows:
        if r.status == "ACTIVE":
            assert allocations[r.vlan_assignment_id].status == "ACTIVE"


async def test_a_lost_retry_join_owes_its_removal_until_it_succeeds_then_re_allocates(
    session_factory, pg_engine, tagged, pending
):
    """End to end on a real race: the release holds its guarded UPDATE uncommitted while
    a retry pass's join waits on the row lock, so the join loses after its add_to_vlan
    landed on the number N. The retried row named an older, RELEASED allocation until
    then, and the pass resolved N's for it, so it did not hold N's (WIRE-VLAN-4). Its
    undo fails: the row owes the removal, and names N from that write on.
    The next retry removes the port from N and turns the row into a pending join, still
    on N; the one after re-allocates and adds on the fresh number. At every step a row
    names N until the removal succeeded, and no ACTIVE membership sits on an allocation
    that is not ACTIVE."""
    from app.services.l2_membership_service import (
        JOIN_LOST_ALLOCATION_RELEASED,
        JOIN_UNDO_PENDING_REMOVAL,
    )
    from app.services.vlan_service import _derive_vlan_id
    from app.services.wiring_retry_service import _reattempt_l2_rows

    h = _Harness(n_switches=1)
    switch = h.switches[0]
    preferred = _derive_vlan_id(str(h.reservation))
    vlan_id, older_vlan = [
        n for n in await _free_vlan_numbers(session_factory, 3) if n != preferred
    ][:2]
    wires = [
        {
            "device_a_id": h.dut,
            "port_a": "eth0",
            "device_b_id": switch,
            "port_b": "0/0/1",
            "layer": "L1",
            "physical_connection_id": None,
            "edge_key": None,
        }
    ]

    async def _retry(get_db):
        async with session_factory() as s:
            rows = [await s.get(L2PortAssignment, rid)]
        return await _reattempt_l2_rows(rows, get_db, ctx=h.reader())

    try:
        alloc = await _seed(session_factory, h, vlan_id, scope=[switch], defined=[switch])
        older = await _seed(
            session_factory, h, older_vlan, scope=[switch], defined=[], status="RELEASED"
        )
        rid = await _seed_failed_join(session_factory, h, older, "0/0/1", "boom")
        before = await _foreign_snapshot(session_factory, h)
        gate = pending.gate()
        release_engine, _ = tagged("release")
        retry_engine, retry_app = tagged("retry")
        outcomes: list[bool] = []
        with h.patches(wires=wires):
            # Pass 1: the join loses to a held release, and its undo fails.
            h.fail = {"remove_from_vlan"}
            release = pending.task(
                _releaser(
                    "no_removal",
                    _gated_maker(release_engine, gate),
                    alloc,
                    outcomes,
                    reader=h.reader(),
                )
            )
            await asyncio.wait_for(gate.inside.wait(), COORDINATION_TIMEOUT)
            retry = pending.task(
                _retry(_session_ctx(async_sessionmaker(retry_engine, expire_on_commit=False)))
            )
            waited = await _seen_waiting(pg_engine, retry_app, retry)
            release_was_holding = not gate.returned
            gate.proceed.set()
            await asyncio.wait_for(asyncio.gather(release, retry), COORDINATION_TIMEOUT)
            assert release_was_holding and waited and outcomes == [True]
            assert h.of("add_to_vlan") == [(switch, vlan_id)]
            assert set(h.of("remove_from_vlan")) == {(switch, vlan_id)}
            row = await _own_row(session_factory, rid)
            assert (row.status, row.intended, row.last_error, row.vlan_assignment_id) == (
                "FAILED",
                "RELEASED",
                JOIN_UNDO_PENDING_REMOVAL,
                alloc,
            )
            await _assert_number_tracked(session_factory, h, alloc)

            # Pass 2: the removal succeeds; the row is a pending join, still on N.
            h.fail = set()
            h.calls.clear()
            await _retry(_session_ctx(session_factory))
            assert h.of("remove_from_vlan") == [(switch, vlan_id)]
            assert h.of("add_to_vlan") == []
            row = await _own_row(session_factory, rid)
            assert (row.status, row.intended, row.last_error, row.vlan_assignment_id) == (
                "FAILED",
                "ACTIVE",
                JOIN_LOST_ALLOCATION_RELEASED,
                alloc,
            )
            # Hide the row from the gate stack's own tick again (the pending join was
            # written with attempts 0); the pass below loads it by id.
            async with session_factory() as s:
                await s.execute(
                    update(L2PortAssignment)
                    .where(L2PortAssignment.id == rid)
                    .values(attempts=HIDDEN_ATTEMPTS)
                )
                await s.commit()

            # Pass 3: re-allocated, then added on the fresh number.
            h.calls.clear()
            await _retry(_session_ctx(session_factory))
            allocations = await _own_allocations(session_factory, h)
            (fresh,) = [a for a in allocations.values() if a.status == "ACTIVE"]
            assert fresh.vlan_id != vlan_id
            assert h.of("add_to_vlan") == [(switch, fresh.vlan_id)]
            row = await _own_row(session_factory, rid)
            assert (row.status, row.vlan_assignment_id) == ("ACTIVE", fresh.id)
        await _assert_invariants(session_factory, h, before)
    finally:
        await pending.settle()
        await _cleanup(session_factory, h)


async def test_a_removal_planned_on_one_number_leaves_a_row_owing_another_on_a_used_ledger(
    session_factory, pending
):
    """The settle and release after a removal, on a real Postgres (issues #1413 and
    #2132), run in sequence: a retry pass loads a failed leave on N1, then a lost
    join's key-based owed write records the removal from N2 as owed. Since #2132 that
    write never takes the leave, which owes its own removal from N1: it inserts a row
    of its own on N2. The pass drives the removal it planned, from N1, and that success
    releases the leave (on the driven allocation) and leaves the row owing N2 as it is,
    neither settled into a pending join nor released; no foreign row changes. The
    release's row lock is pinned by the staged test below."""
    from app.services.l2_membership_service import JOIN_UNDO_PENDING_REMOVAL, record_l2_failed
    from app.services.wiring_claim import WiringRowClaims
    from app.services.wiring_retry_service import _reattempt_l2_rows

    h = _Harness(n_switches=1)
    switch = h.switches[0]
    n1_vlan, n2_vlan = await _free_vlan_numbers(session_factory, 2)
    try:
        n1 = await _seed(session_factory, h, n1_vlan, scope=[switch], defined=[], status="RELEASED")
        n2 = await _seed(session_factory, h, n2_vlan, scope=[switch], defined=[], status="RELEASED")
        rid = await _seed_failed_join(session_factory, h, n1, "0/0/1", "boom")
        async with session_factory() as s:
            await s.execute(
                update(L2PortAssignment)
                .where(L2PortAssignment.id == rid)
                .values(intended="RELEASED")
            )
            await s.commit()
        before = await _foreign_snapshot(session_factory, h)
        async with session_factory() as s:
            loaded = await s.get(L2PortAssignment, rid)
        async with session_factory() as s:
            await record_l2_failed(
                s,
                h.reservation,
                n2,
                switch,
                "0/0/1",
                1,
                JOIN_UNDO_PENDING_REMOVAL,
                intended="RELEASED",
            )
        with h.patches(wires=[]):
            await _reattempt_l2_rows(
                [loaded], _session_ctx(session_factory), claims=WiringRowClaims(), ctx=h.reader()
            )
        assert h.of("remove_from_vlan") == [(switch, n1_vlan)]
        row = await _own_row(session_factory, rid)
        assert (row.status, row.vlan_assignment_id) == ("RELEASED", n1)
        live = [r for r in await _own_memberships(session_factory, h) if r.status != "RELEASED"]
        assert [(r.status, r.intended, r.last_error, r.vlan_assignment_id) for r in live] == [
            ("FAILED", "RELEASED", JOIN_UNDO_PENDING_REMOVAL, n2)
        ]
        assert live[0].id != rid
        await _assert_invariants(session_factory, h, before)
    finally:
        await pending.settle()
        await _cleanup(session_factory, h)


async def test_a_release_holding_its_row_lock_makes_a_keyed_owed_write_record_a_fresh_row(
    session_factory, pg_engine, tagged, pending
):
    """Two sessions, staged (issue #1413). R, the release after a removal from N1 of a
    pending join on N1 (a row the owed write below may take; since #2132 a failed leave
    on N1 is not one, so that write would neither read nor wait on it), reads the row
    FOR UPDATE and is stopped before its commit with that lock alone held. W, a lost
    join's key-based owed write onto N2 (the reconcile's path), reads the key FOR UPDATE
    and is seen waiting on that lock. R commits the row RELEASED; W's read then
    re-checks `status != RELEASED` on the row as committed, finds no live row for the
    key, and inserts a fresh row owing N2. The RELEASED row is not rewritten, a row
    names N2, and no foreign row changes."""
    from app.services.l2_membership_service import (
        JOIN_UNDO_PENDING_REMOVAL,
        record_l2_failed,
        release_l2_membership,
    )

    h = _Harness(n_switches=1)
    switch = h.switches[0]
    n1_vlan, n2_vlan = await _free_vlan_numbers(session_factory, 2)
    try:
        n1 = await _seed(session_factory, h, n1_vlan, scope=[switch], defined=[], status="RELEASED")
        n2 = await _seed(session_factory, h, n2_vlan, scope=[switch], defined=[], status="RELEASED")
        rid = await _seed_failed_join(session_factory, h, n1, "0/0/1", "boom")
        before = await _foreign_snapshot(session_factory, h)
        gate = pending.gate(flush_first=False)
        release_engine, _ = tagged("release")
        writer_engine, writer_app = tagged("owedwrite")
        outcome: list = []

        async def _release():
            async with _gated_maker(release_engine, gate)() as s:
                outcome.append(
                    await release_l2_membership(
                        s, h.reservation, switch, "0/0/1", expected_vlan_assignment_id=n1
                    )
                )

        async def _owed_write():
            async with async_sessionmaker(writer_engine, expire_on_commit=False)() as s:
                await record_l2_failed(
                    s,
                    h.reservation,
                    n2,
                    switch,
                    "0/0/1",
                    HIDDEN_ATTEMPTS,
                    JOIN_UNDO_PENDING_REMOVAL,
                    intended="RELEASED",
                )

        release = pending.task(_release())
        await asyncio.wait_for(gate.inside.wait(), COORDINATION_TIMEOUT)
        writer = pending.task(_owed_write())
        waited = await _seen_waiting(pg_engine, writer_app, writer)
        release_was_holding = not gate.returned
        gate.proceed.set()
        await asyncio.wait_for(asyncio.gather(release, writer), COORDINATION_TIMEOUT)
        assert waited and release_was_holding
        assert outcome and outcome[0] is not None and outcome[0].id == rid

        old = await _own_row(session_factory, rid)
        assert (old.status, old.intended, old.last_error, old.vlan_assignment_id) == (
            "RELEASED",
            "RELEASED",
            None,
            n1,
        )
        assert old.released_at is not None
        live = [r for r in await _own_memberships(session_factory, h) if r.status != "RELEASED"]
        assert [(r.status, r.intended, r.last_error, r.vlan_assignment_id) for r in live] == [
            ("FAILED", "RELEASED", JOIN_UNDO_PENDING_REMOVAL, n2)
        ]
        assert live[0].id != rid and live[0].attempts >= HIDDEN_ATTEMPTS
        await _assert_invariants(session_factory, h, before)
    finally:
        await pending.settle()
        await _cleanup(session_factory, h)


async def test_a_stale_build_park_waiting_on_a_release_never_rewrites_the_released_row(
    session_factory, pg_engine, tagged, pending
):
    """Two sessions, staged (issue #1413). R, the release after a removal from N1 of a
    pending build on N1, holds the row FOR UPDATE and is stopped before its commit. P,
    the stale-build park (`park_stale_l2_build`) of the same row, reads it FOR UPDATE and
    is seen waiting. R commits RELEASED; P then reads the row as committed, finds it no
    longer FAILED, and writes nothing: the RELEASED row keeps its reason, attempts, and
    release stamp, and no foreign row changes."""
    from app.services.l2_membership_service import park_stale_l2_build, release_l2_membership

    h = _Harness(n_switches=1)
    switch = h.switches[0]
    (n1_vlan,) = await _free_vlan_numbers(session_factory, 1)
    try:
        n1 = await _seed(session_factory, h, n1_vlan, scope=[switch], defined=[], status="RELEASED")
        rid = await _seed_failed_join(session_factory, h, n1, "0/0/1", "boom")
        before = await _foreign_snapshot(session_factory, h)
        gate = pending.gate(flush_first=False)
        release_engine, _ = tagged("release")
        park_engine, park_app = tagged("stalepark")

        async def _release():
            async with _gated_maker(release_engine, gate)() as s:
                await release_l2_membership(
                    s, h.reservation, switch, "0/0/1", expected_vlan_assignment_id=n1
                )

        async def _park():
            async with async_sessionmaker(park_engine, expire_on_commit=False)() as s:
                await park_stale_l2_build(s, rid, "stale build reason")

        release = pending.task(_release())
        await asyncio.wait_for(gate.inside.wait(), COORDINATION_TIMEOUT)
        park = pending.task(_park())
        waited = await _seen_waiting(pg_engine, park_app, park)
        release_was_holding = not gate.returned
        gate.proceed.set()
        await asyncio.wait_for(asyncio.gather(release, park), COORDINATION_TIMEOUT)
        assert waited and release_was_holding
        row = await _own_row(session_factory, rid)
        assert (row.status, row.intended, row.last_error, row.attempts) == (
            "RELEASED",
            "RELEASED",
            None,
            HIDDEN_ATTEMPTS,
        )
        assert row.released_at is not None
        await _assert_invariants(session_factory, h, before)
    finally:
        await pending.settle()
        await _cleanup(session_factory, h)


async def test_a_join_waiting_on_a_release_of_a_frozen_holders_row_never_rewrites_it(
    session_factory, pg_engine, tagged, pending
):
    """Two sessions, staged (issue #1413, the frozen-holder park of #479). R, the release
    after a removal of a frozen holder reservation's ACTIVE membership on the port,
    holds that row FOR UPDATE and is stopped before its commit. J, this reservation's
    join on the same port, reads the other reservations' ACTIVE rows on the port FOR
    UPDATE and is seen waiting. R commits the row RELEASED; J's read then re-checks
    `status = ACTIVE` on the row as committed and skips it: the RELEASED row is not
    rewritten FAILED, and J records its own membership ACTIVE. Every other foreign row
    is unchanged."""
    from app.services.l2_membership_service import release_l2_membership

    h = _Harness(n_switches=1)
    switch = h.switches[0]
    holder = uuid.uuid4()
    vlan_id, holder_vlan = await _free_vlan_numbers(session_factory, 2)
    try:
        alloc = await _seed(session_factory, h, vlan_id, scope=[switch], defined=[switch])
        async with session_factory() as s:
            holder_alloc = VlanAssignment(
                reservation_id=holder,
                fabric_id=uuid.uuid4(),
                vlan_id=holder_vlan,
                switch_device_ids=[switch],
                defined_switch_ids=[],
                status="ACTIVE",
            )
            s.add(holder_alloc)
            await s.flush()
            holder_row = L2PortAssignment(
                reservation_id=holder,
                vlan_assignment_id=holder_alloc.id,
                switch_device_id=uuid.UUID(switch),
                port="0/0/1",
                intended="ACTIVE",
                status="ACTIVE",
            )
            s.add(holder_row)
            s.add(ReservationWiringState(reservation_id=holder, frozen=True))
            await s.commit()
            holder_alloc_id, holder_row_id = holder_alloc.id, holder_row.id

        def _others(snapshot):
            allocations, memberships = snapshot
            return (
                [row for row in allocations if row[1] != holder],
                [row for row in memberships if row[1] != holder],
            )

        before = _others(await _foreign_snapshot(session_factory, h))
        gate = pending.gate(flush_first=False)
        release_engine, _ = tagged("holderrelease")
        join_engine, join_app = tagged("join")
        joined: list = []

        async def _release():
            async with _gated_maker(release_engine, gate)() as s:
                await release_l2_membership(
                    s, holder, switch, "0/0/1", expected_vlan_assignment_id=holder_alloc_id
                )

        async def _join():
            async with async_sessionmaker(join_engine, expire_on_commit=False)() as s:
                joined.append(
                    await record_l2_membership_active(s, h.reservation, alloc, switch, "0/0/1")
                )

        release = pending.task(_release())
        await asyncio.wait_for(gate.inside.wait(), COORDINATION_TIMEOUT)
        join = pending.task(_join())
        waited = await _seen_waiting(pg_engine, join_app, join)
        release_was_holding = not gate.returned
        gate.proceed.set()
        await asyncio.wait_for(asyncio.gather(release, join), COORDINATION_TIMEOUT)
        assert waited and release_was_holding

        async with session_factory() as s:
            held = await s.get(L2PortAssignment, holder_row_id)
        assert (held.status, held.intended, held.last_error, held.attempts) == (
            "RELEASED",
            "RELEASED",
            None,
            0,
        )
        assert held.released_at is not None
        assert joined and joined[0] is not None
        assert (joined[0].status, joined[0].vlan_assignment_id) == ("ACTIVE", alloc)
        assert _others(await _foreign_snapshot(session_factory, h)) == before
        allocations = await _own_allocations(session_factory, h)
        for m in await _own_memberships(session_factory, h):
            if m.status == "ACTIVE":
                assert allocations[m.vlan_assignment_id].status == "ACTIVE"
    finally:
        await pending.settle()
        async with session_factory() as s:
            for model in (L2PortAssignment, VlanAssignment, ReservationWiringState):
                await s.execute(delete(model).where(model.reservation_id == holder))
            await s.commit()
        await _cleanup(session_factory, h)


# The two forced plans of the lock-order test: one connection walks the partial unique
# index (rows in VLAN allocation order), the other scans the heap (rows in physical
# order). Custom plans, so the index's `status = 'ACTIVE'` predicate is usable.
_INDEX_PLAN = {
    "enable_seqscan": "off",
    "enable_bitmapscan": "off",
    "plan_cache_mode": "force_custom_plan",
}
_HEAP_PLAN = {
    "enable_indexscan": "off",
    "enable_indexonlyscan": "off",
    "enable_bitmapscan": "off",
    "plan_cache_mode": "force_custom_plan",
}


def _planned_engine(application_name: str, plan: dict):
    settings = {
        "search_path": EXECUTION_SCHEMA,
        "lock_timeout": LOCK_TIMEOUT,
        "application_name": application_name,
        **plan,
    }
    return create_async_engine(PG_DSN, connect_args={"server_settings": settings})


def _foreign_rows_on_port(switch: str, port: str, reservation):
    """The frozen-holder park's read in `record_l2_membership_active`, without its lock
    and its ORDER BY: the order the connection's plan yields."""
    return select(L2PortAssignment.id).where(
        L2PortAssignment.switch_device_id == uuid.UUID(switch),
        L2PortAssignment.port == port,
        L2PortAssignment.reservation_id != reservation,
        L2PortAssignment.status == "ACTIVE",
    )


async def test_two_joins_on_one_port_lock_its_foreign_rows_in_one_order(
    session_factory, pg_engine, pending
):
    """Two sessions whose plans differ (issue #1413). Two other reservations hold the
    port ACTIVE (not frozen, so the frozen-holder park only reads them, FOR UPDATE).
    J1 runs on a connection forced onto the partial unique index, which yields the two
    rows in VLAN allocation order, and J2 on one forced onto a heap scan, which yields
    them in the opposite (physical) order; the test seeds until the two orders differ.
    A third session holds the row J1's plan yields first (and J2's last). J1 starts and
    is seen waiting on it, then J2 starts and is seen waiting, and the third session
    commits. Locked in plan order, J2 would already hold its first row and wait on the
    held one behind J1, J1 would then take the held row and wait on J2's, and Postgres
    would abort one with a deadlock. Locked in id order, both joins take the rows in
    one order, both finish and record their memberships ACTIVE, and the holders' rows
    are left as they are."""
    h = _Harness(n_switches=1)
    switch = h.switches[0]
    port = "0/0/1"
    second = uuid.uuid4()
    holders = [uuid.uuid4(), uuid.uuid4()]
    vlan_one, vlan_two = await _free_vlan_numbers(session_factory, 2)
    engines = []
    try:
        alloc_one = await _seed(session_factory, h, vlan_one, scope=[switch], defined=[switch])
        async with session_factory() as s:
            alloc = VlanAssignment(
                reservation_id=second,
                fabric_id=h.fabric,
                vlan_id=vlan_two,
                switch_device_ids=[switch],
                defined_switch_ids=[switch],
                created_switch_ids=[switch],
                status="ACTIVE",
            )
            s.add(alloc)
            await s.commit()
            alloc_two = alloc.id

        index_app = f"herd-test-1413-ix-{uuid.uuid4().hex[:10]}"
        heap_app = f"herd-test-1413-hp-{uuid.uuid4().hex[:10]}"
        index_engine = _planned_engine(index_app, _INDEX_PLAN)
        heap_engine = _planned_engine(heap_app, _HEAP_PLAN)
        hold_engine = _engine()
        engines += [index_engine, heap_engine, hold_engine]

        async def _order(engine) -> list:
            async with async_sessionmaker(engine)() as s:
                return list(
                    (await s.execute(_foreign_rows_on_port(switch, port, h.reservation)))
                    .scalars()
                    .all()
                )

        # Seed the two holder rows; their allocation ids (no allocation rows, so no
        # release pass ever reads them) set the index order. Re-seed with the ids
        # swapped until the heap order is the opposite of the index order.
        low, high = uuid.UUID(int=uuid.uuid4().int >> 8), uuid.UUID(int=(0xFF << 120) | 1)
        holder_ids: list = []
        for attempt in range(10):
            first, later = (high, low) if attempt % 2 == 0 else (low, high)
            async with session_factory() as s:
                await s.execute(
                    delete(L2PortAssignment).where(L2PortAssignment.reservation_id.in_(holders))
                )
                await s.commit()
            for holder, va in zip(holders, (first, later)):
                async with session_factory() as s:
                    row = L2PortAssignment(
                        reservation_id=holder,
                        vlan_assignment_id=va,
                        switch_device_id=uuid.UUID(switch),
                        port=port,
                        intended="ACTIVE",
                        status="ACTIVE",
                    )
                    s.add(row)
                    await s.commit()
            by_index, by_heap = await _order(index_engine), await _order(heap_engine)
            if len(by_index) == 2 and by_index == list(reversed(by_heap)):
                holder_ids = by_index
                break
        assert holder_ids, "could not stage two plans yielding the rows in opposite orders"

        def _without_second(snapshot):
            allocations, memberships = snapshot
            return (
                [row for row in allocations if row[1] != second],
                [row for row in memberships if row[1] != second],
            )

        before = _without_second(await _foreign_snapshot(session_factory, h))

        # The holder takes only the row J1's plan yields first and J2's yields last.
        hold = pending.session(async_sessionmaker(hold_engine))
        await hold.execute(
            select(L2PortAssignment.id)
            .where(L2PortAssignment.id == holder_ids[0])
            .with_for_update()
        )
        results: dict = {}

        async def _join(name, engine, reservation, allocation):
            async with async_sessionmaker(engine, expire_on_commit=False)() as s:
                results[name] = await record_l2_membership_active(
                    s, reservation, allocation, switch, port
                )

        # J1 first, seen waiting (it then holds that row's tuple lock), then J2, seen
        # waiting too.
        one = pending.task(_join("one", index_engine, h.reservation, alloc_one))
        waited_one = await _seen_waiting(pg_engine, index_app, one)
        two = pending.task(_join("two", heap_engine, second, alloc_two))
        waited_two = await _seen_waiting(pg_engine, heap_app, two)
        await hold.commit()
        outcomes = await asyncio.wait_for(
            asyncio.gather(one, two, return_exceptions=True), COORDINATION_TIMEOUT
        )
        assert waited_one and waited_two
        assert [type(o).__name__ for o in outcomes if isinstance(o, BaseException)] == []
        assert (results["one"].status, results["one"].vlan_assignment_id) == ("ACTIVE", alloc_one)
        assert (results["two"].status, results["two"].vlan_assignment_id) == ("ACTIVE", alloc_two)
        async with session_factory() as s:
            held = (
                (
                    await s.execute(
                        select(L2PortAssignment).where(L2PortAssignment.id.in_(holder_ids))
                    )
                )
                .scalars()
                .all()
            )
        assert sorted((r.status, r.intended, r.last_error) for r in held) == [
            ("ACTIVE", "ACTIVE", None),
            ("ACTIVE", "ACTIVE", None),
        ]
        assert _without_second(await _foreign_snapshot(session_factory, h)) == before
    finally:
        await pending.settle()
        extra = [*holders, second]
        async with session_factory() as s:
            for model in (L2PortAssignment, VlanAssignment, ReservationWiringState):
                await s.execute(delete(model).where(model.reservation_id.in_(extra)))
            await s.commit()
        await _cleanup(session_factory, h)
        for engine in engines:
            await engine.dispose()


# --- the terminal teardown keeps a number a live membership holds on the port (#2081) ---


async def _seed_teardown_row(session_factory, h: _Harness, allocation_id, switch, port, kind):
    """An own row the terminal teardown (or, for the last two kinds, the wiring_changed
    reconcile) would remove from `allocation_id`'s number: one that owes a lost join's
    removal ("owed"), a lost join left FAILED intended ACTIVE ("lost_join"), or an
    ordinary timed-out build FAILED intended ACTIVE ("ordinary")."""
    from app.services.l2_membership_service import JOIN_UNDO_PENDING_REMOVAL

    owed = kind == "owed"
    reason = {
        "owed": JOIN_UNDO_PENDING_REMOVAL,
        "lost_join": JOIN_LOST_ALLOCATION_RELEASED,
        "ordinary": "Execution timed out after 30s",
    }[kind]
    async with session_factory() as s:
        row = L2PortAssignment(
            reservation_id=h.reservation,
            vlan_assignment_id=allocation_id,
            switch_device_id=uuid.UUID(switch),
            port=port,
            intended="RELEASED" if owed else "ACTIVE",
            status="FAILED",
            attempts=HIDDEN_ATTEMPTS,
            last_error=reason,
        )
        s.add(row)
        await s.commit()
        return row.id


async def _freeze(session_factory, h: _Harness):
    async with session_factory() as s:
        await s.merge(ReservationWiringState(reservation_id=h.reservation, frozen=True))
        await s.commit()


async def _unfreeze(session_factory, h: _Harness):
    async with session_factory() as s:
        await s.execute(
            delete(ReservationWiringState).where(
                ReservationWiringState.reservation_id == h.reservation
            )
        )
        await s.commit()


async def _teardown(session_factory, h: _Harness):
    from app.services.nats_consumer import _teardown_from_ledgers

    with h.patches():
        await _teardown_from_ledgers(str(h.reservation), h.reader(), _session_ctx(session_factory))


@pytest.mark.parametrize("kind", ["owed", "lost_join"])
async def test_the_teardown_keeps_a_number_a_foreign_membership_holds_live_on_a_used_ledger(
    session_factory, pending, kind
):
    """Issue #2081 on a real Postgres and a used ledger: the reservation's teardown
    reads two own rows on its released allocation's number N, one on (switch 0, 9/9/1),
    where another reservation's ACTIVE membership on an ACTIVE allocation holds N (the
    foreign rows `_seed` writes), and one on (switch 1, 9/9/1), where nothing holds it.
    Only the second port is removed from N; the first row is released with no driver
    call and no hold left on it, and every foreign row is unchanged."""
    h = _Harness(n_switches=2)
    (vlan,) = await _free_vlan_numbers(session_factory, 1)
    try:
        released = await _seed(
            session_factory, h, vlan, scope=h.switches, defined=[], status="RELEASED"
        )
        held = await _seed_teardown_row(session_factory, h, released, h.switches[0], "9/9/1", kind)
        free = await _seed_teardown_row(session_factory, h, released, h.switches[1], "9/9/1", kind)
        await _freeze(session_factory, h)
        before = await _foreign_snapshot(session_factory, h)

        await _teardown(session_factory, h)

        assert h.of("remove_from_vlan") == [(h.switches[1], vlan)]
        for rid in (held, free):
            row = await _own_row(session_factory, rid)
            assert (row.status, row.intended, row.last_error, row.claimed_until) == (
                "RELEASED",
                "RELEASED",
                None,
                None,
            )
            assert row.vlan_assignment_id == released
        await _assert_invariants(session_factory, h, before)
    finally:
        await pending.settle()
        await _unfreeze(session_factory, h)
        await _cleanup(session_factory, h)


@pytest.mark.parametrize("kind", ["owed", "lost_join"])
async def test_a_holder_committed_after_the_teardown_read_keeps_the_port_on_postgres(
    session_factory, pending, kind
):
    """The order pinned: another reservation's ACTIVE membership of N on the port is
    committed, on its own connection, after the teardown read the reservation's FAILED
    rows and before the check under the row's lock. The check, a new statement in a new
    transaction, sees it: no removal is driven, the own row is released with no driver
    call, and the holder's row and every other foreign row are unchanged. (A holder
    committed after the check, before the driver call, is the two-step window the
    specification records; it is not pinned here.)"""
    from app.services import l2_membership_service

    h = _Harness(n_switches=1)
    switch = h.switches[0]
    (vlan,) = await _free_vlan_numbers(session_factory, 1)
    joined: list[uuid.UUID] = []
    try:
        released = await _seed(
            session_factory, h, vlan, scope=[switch], defined=[], status="RELEASED"
        )
        rid = await _seed_teardown_row(session_factory, h, released, switch, "7/7/1", kind)
        await _freeze(session_factory, h)
        before = await _foreign_snapshot(session_factory, h)
        async with session_factory() as s:
            rival = (
                await s.execute(
                    select(VlanAssignment.id).where(
                        VlanAssignment.reservation_id == h.foreign,
                        VlanAssignment.status == "ACTIVE",
                        VlanAssignment.vlan_id == vlan,
                    )
                )
            ).scalar_one()

        real = l2_membership_service.failed_memberships_for_reservation

        async def _read_then_holder_joins(db, reservation_id):
            rows = await real(db, reservation_id)
            async with session_factory() as s:
                row = L2PortAssignment(
                    reservation_id=h.foreign,
                    vlan_assignment_id=rival,
                    switch_device_id=uuid.UUID(switch),
                    port="7/7/1",
                    intended="ACTIVE",
                    status="ACTIVE",
                )
                s.add(row)
                await s.commit()
                joined.append(row.id)
            return rows

        with patch.object(
            l2_membership_service,
            "failed_memberships_for_reservation",
            new=_read_then_holder_joins,
        ):
            await _teardown(session_factory, h)

        assert len(joined) == 1
        assert h.of("remove_from_vlan") == []
        row = await _own_row(session_factory, rid)
        assert (row.status, row.claimed_until, row.vlan_assignment_id) == (
            "RELEASED",
            None,
            released,
        )
        holder = await _own_row(session_factory, joined[0])
        assert (holder.status, holder.intended, holder.vlan_assignment_id) == (
            "ACTIVE",
            "ACTIVE",
            rival,
        )
        allocations, memberships = await _foreign_snapshot(session_factory, h)
        assert (allocations, [m for m in memberships if m[0] != joined[0]]) == before
        await _assert_own_invariants(session_factory, h)
    finally:
        await pending.settle()
        await _unfreeze(session_factory, h)
        await _cleanup(session_factory, h)


async def _assert_own_invariants(session_factory, h: _Harness):
    """The rest of `_assert_invariants` for a test that added a foreign row and compares
    the foreign rows itself: no own ACTIVE membership on an allocation that is not
    ACTIVE, no create_vlan driven, and no execution run written for the foreign
    reservation."""
    allocations = await _own_allocations(session_factory, h)
    for m in await _own_memberships(session_factory, h):
        if m.status == "ACTIVE":
            assert allocations[m.vlan_assignment_id].status == "ACTIVE"
    assert h.of("create_vlan") == []
    async with session_factory() as s:
        foreign_runs = (
            await s.execute(select(ExecutionRun.id).where(ExecutionRun.reservation_id == h.foreign))
        ).all()
    assert foreign_runs == []


# --- the wiring_changed reconcile keeps a number a live membership holds on the port (#2092) ---


async def _reconcile(session_factory, h: _Harness):
    """One wiring_changed L2 reconcile of the reservation with nothing intended, so each
    FAILED intended-ACTIVE own row is a stale join it settles."""
    from app.services.nats_consumer import _reconcile_l2_memberships

    with h.patches():
        await _reconcile_l2_memberships(
            str(h.reservation), [], h.reader(), _session_ctx(session_factory)
        )


@pytest.mark.parametrize("kind", ["lost_join", "ordinary"])
async def test_the_reconcile_keeps_a_number_a_foreign_membership_holds_live_on_a_used_ledger(
    session_factory, pending, kind
):
    """Issue #2092 on a real Postgres and a used ledger: the reservation's reconcile
    reads two stale joins on its released allocation's number N, one on (switch 0,
    9/9/1), where another reservation's ACTIVE membership on an ACTIVE allocation holds
    N (the foreign rows `_seed` writes), and one on (switch 1, 9/9/1), where nothing
    holds it. Only the second port is removed from N; the first row is released with no
    driver call and no hold left on it, and every foreign row is unchanged."""
    h = _Harness(n_switches=2)
    (vlan,) = await _free_vlan_numbers(session_factory, 1)
    try:
        released = await _seed(
            session_factory, h, vlan, scope=h.switches, defined=[], status="RELEASED"
        )
        held = await _seed_teardown_row(session_factory, h, released, h.switches[0], "9/9/1", kind)
        free = await _seed_teardown_row(session_factory, h, released, h.switches[1], "9/9/1", kind)
        before = await _foreign_snapshot(session_factory, h)

        await _reconcile(session_factory, h)

        assert h.of("remove_from_vlan") == [(h.switches[1], vlan)]
        for rid in (held, free):
            row = await _own_row(session_factory, rid)
            assert (row.status, row.intended, row.last_error, row.claimed_until) == (
                "RELEASED",
                "RELEASED",
                None,
                None,
            )
            assert row.vlan_assignment_id == released
        await _assert_invariants(session_factory, h, before)
    finally:
        await pending.settle()
        await _cleanup(session_factory, h)


@pytest.mark.parametrize("claimed", [False, True], ids=["unclaimed", "claimed_meanwhile"])
async def test_a_holder_committed_after_the_reconcile_read_keeps_the_port_on_postgres(
    session_factory, pending, claimed
):
    """The order pinned: another reservation's ACTIVE membership of N on the port is
    committed, on its own connection, after the reconcile read the reservation's FAILED
    rows and before the row's step in the apply. The check, under the row's lock at
    that step, sees it: no removal is driven. A row no pass claimed is released with no
    driver call; a row another pass claimed in the same window (a retry's build claim,
    committed with the holder) is parked FAILED intended RELEASED under the stale-build
    reason, attempts 0, its claim cleared and no hold written, for the release retry.
    The holder's row and every other foreign row are unchanged. (A holder committed
    after the check, before the driver call, is the two-step window the specification
    records; it is not pinned here.)"""
    from datetime import datetime, timedelta, timezone

    from app.services import l2_membership_service

    h = _Harness(n_switches=1)
    switch = h.switches[0]
    (vlan,) = await _free_vlan_numbers(session_factory, 1)
    joined: list[uuid.UUID] = []
    claim = datetime.now(timezone.utc) + timedelta(minutes=10)
    try:
        released = await _seed(
            session_factory, h, vlan, scope=[switch], defined=[], status="RELEASED"
        )
        rid = await _seed_teardown_row(session_factory, h, released, switch, "7/7/1", "lost_join")
        before = await _foreign_snapshot(session_factory, h)
        async with session_factory() as s:
            rival = (
                await s.execute(
                    select(VlanAssignment.id).where(
                        VlanAssignment.reservation_id == h.foreign,
                        VlanAssignment.status == "ACTIVE",
                        VlanAssignment.vlan_id == vlan,
                    )
                )
            ).scalar_one()

        real = l2_membership_service.failed_memberships_for_reservation

        async def _read_then_holder_joins(db, reservation_id):
            rows = await real(db, reservation_id)
            async with session_factory() as s:
                row = L2PortAssignment(
                    reservation_id=h.foreign,
                    vlan_assignment_id=rival,
                    switch_device_id=uuid.UUID(switch),
                    port="7/7/1",
                    intended="ACTIVE",
                    status="ACTIVE",
                )
                s.add(row)
                if claimed:
                    await s.execute(
                        update(L2PortAssignment)
                        .where(L2PortAssignment.id == rid)
                        .values(claimed_until=claim)
                    )
                await s.commit()
                joined.append(row.id)
            return rows

        with patch.object(
            l2_membership_service,
            "failed_memberships_for_reservation",
            new=_read_then_holder_joins,
        ):
            await _reconcile(session_factory, h)

        assert len(joined) == 1
        assert h.of("remove_from_vlan") == []
        row = await _own_row(session_factory, rid)
        if claimed:
            from app.services.nats_consumer import WIRING_STALE_BUILD_REASON

            assert (row.status, row.intended, row.attempts, row.last_error) == (
                "FAILED",
                "RELEASED",
                0,
                WIRING_STALE_BUILD_REASON,
            )
            assert (row.claimed_until, row.vlan_assignment_id) == (None, released)
        else:
            assert (row.status, row.claimed_until, row.vlan_assignment_id) == (
                "RELEASED",
                None,
                released,
            )
        holder = await _own_row(session_factory, joined[0])
        assert (holder.status, holder.intended, holder.vlan_assignment_id) == (
            "ACTIVE",
            "ACTIVE",
            rival,
        )
        allocations, memberships = await _foreign_snapshot(session_factory, h)
        assert (allocations, [m for m in memberships if m[0] != joined[0]]) == before
        await _assert_own_invariants(session_factory, h)
    finally:
        await pending.settle()
        await _cleanup(session_factory, h)


@pytest.mark.parametrize("port", ["9/9/1", "9/9/3"], ids=["number_held", "number_free"])
async def test_a_build_in_flight_when_the_reconcile_reaches_its_row_ends_undone_on_postgres(
    session_factory, pending, port
):
    """Review of #2102, must-fix 1, each party on its own connection. A lost join's row
    R on the released allocation's number N is retried: the retry claims R, reads the
    port as intended, resolves a fresh allocation Y, and its add_to_vlan of Y's number
    blocks in the driver. The save drops the port and the wiring_changed reconcile runs
    to the end. On 9/9/1, where another reservation's ACTIVE membership on an ACTIVE
    allocation holds N (the foreign rows `_seed` writes), R is parked FAILED intended
    RELEASED, attempts 0, its claim cleared, and N is never removed; on 9/9/3 the same
    park is followed by the removal of N and R ends RELEASED. Either way the
    reservation-wide check releases Y, and once the add returns the build loses to that
    release: its add is undone (Y's number removed from the port) and its failure write
    is refused, so R keeps the reconcile's values. On 9/9/1 a later retry then releases
    R with no driver call (WIRE-LEDGER-16). No own ACTIVE membership is left and every
    foreign row is unchanged."""
    from app.services.nats_consumer import WIRING_STALE_BUILD_REASON, _reconcile_l2_memberships
    from app.services.vlan_service import _derive_vlan_id
    from app.services.wiring_retry_service import _reattempt_l2_rows

    h = _Harness(n_switches=1)
    switch = h.switches[0]
    held = port == "9/9/1"
    preferred = _derive_vlan_id(str(h.reservation))
    vlan = next(n for n in await _free_vlan_numbers(session_factory, 2) if n != preferred)
    wires = [
        {
            "device_a_id": h.dut,
            "port_a": "eth0",
            "device_b_id": switch,
            "port_b": port,
            "layer": "L1",
            "physical_connection_id": None,
            "edge_key": None,
        }
    ]
    pending.harnesses.append(h)
    try:
        released = await _seed(
            session_factory, h, vlan, scope=[switch], defined=[], status="RELEASED"
        )
        rid = await _seed_teardown_row(session_factory, h, released, switch, port, "lost_join")
        before = await _foreign_snapshot(session_factory, h)
        rows = [await _own_row(session_factory, rid)]
        h.block = ("add_to_vlan", switch)

        with h.patches(wires=wires):
            retry = pending.task(
                _reattempt_l2_rows(rows, _session_ctx(session_factory), ctx=h.reader())
            )
            assert await asyncio.to_thread(h.blocked.wait, COORDINATION_TIMEOUT)
            assert (await _own_row(session_factory, rid)).claimed_until is not None
            # The save lands: the reconcile reads no intended wire.
            h._wires = []
            await _reconcile_l2_memberships(
                str(h.reservation), [], h.reader(), _session_ctx(session_factory)
            )
            parked = await _own_row(session_factory, rid)
            assert not h.block_returned
            h.unblock.set()
            await asyncio.wait_for(retry, COORDINATION_TIMEOUT)

        allocations = await _own_allocations(session_factory, h)
        (fresh,) = [a for a in allocations.values() if a.id != released]
        assert fresh.status == "RELEASED" and fresh.vlan_id != vlan
        removal = [] if held else [(switch, vlan)]
        assert h.of("add_to_vlan") == [(switch, fresh.vlan_id)]
        assert h.of("remove_from_vlan") == [*removal, (switch, fresh.vlan_id)]
        row = await _own_row(session_factory, rid)
        if held:
            assert (parked.status, parked.intended, parked.attempts, parked.last_error) == (
                "FAILED",
                "RELEASED",
                0,
                WIRING_STALE_BUILD_REASON,
            )
            assert (parked.claimed_until, parked.vlan_assignment_id) == (None, released)
            # The build's failure write was refused: R is as the reconcile parked it.
            assert (row.status, row.intended, row.attempts, row.last_error) == (
                "FAILED",
                "RELEASED",
                0,
                WIRING_STALE_BUILD_REASON,
            )
            assert (row.claimed_until, row.vlan_assignment_id) == (None, released)
            h.calls.clear()
            with h.patches(wires=[]):
                await _reattempt_l2_rows([row], _session_ctx(session_factory), ctx=h.reader())
            assert h.of("remove_from_vlan") == []
            row = await _own_row(session_factory, rid)
        assert (row.status, row.intended, row.claimed_until) == ("RELEASED", "RELEASED", None)
        assert row.vlan_assignment_id == released
        await _assert_invariants(session_factory, h, before)
    finally:
        await pending.settle()
        await _cleanup(session_factory, h)


@pytest.mark.parametrize("then", ["claim_commits", "row_released"])
async def test_the_reconciles_check_waits_for_a_claim_being_written_on_postgres(
    session_factory, pg_engine, tagged, pending, then
):
    """The reconcile's step reads its stale row FOR UPDATE. Another connection holds R's
    row lock with a write uncommitted, as a retry's claim compare-and-swap would: a live
    build claim, or R's release. The number is held live on the port by another
    reservation. The step is seen waiting on the lock in pg_stat_activity and, once the
    write commits, judges the committed row: under the committed claim R is parked
    FAILED intended RELEASED with the claim cleared and None is answered; a row released
    meanwhile is answered as it is, RELEASED, which `RemovalParks` declines. Read
    without the lock, the step sees no claim and releases R over the committed claim."""
    from datetime import datetime, timedelta, timezone

    from app.services.l2_membership_service import park_stale_l2_build_unless_number_held
    from app.services.nats_consumer import WIRING_STALE_BUILD_REASON

    h = _Harness(n_switches=1)
    switch = h.switches[0]
    (vlan,) = await _free_vlan_numbers(session_factory, 1)
    step_engine, step_name = tagged("reconcile-step")
    try:
        released = await _seed(
            session_factory, h, vlan, scope=[switch], defined=[], status="RELEASED"
        )
        rid = await _seed_teardown_row(session_factory, h, released, switch, "9/9/1", "lost_join")
        before = await _foreign_snapshot(session_factory, h)
        read_row = await _own_row(session_factory, rid)

        writer = pending.session(session_factory)
        await writer.execute(
            select(L2PortAssignment).where(L2PortAssignment.id == rid).with_for_update()
        )
        claim = datetime.now(timezone.utc) + timedelta(minutes=10)
        values = (
            {"claimed_until": claim}
            if then == "claim_commits"
            else {"status": "RELEASED", "intended": "RELEASED"}
        )
        await writer.execute(
            update(L2PortAssignment).where(L2PortAssignment.id == rid).values(**values)
        )

        async def _step():
            async with async_sessionmaker(step_engine, expire_on_commit=False)() as db:
                return await park_stale_l2_build_unless_number_held(
                    db, rid, WIRING_STALE_BUILD_REASON, read_row=read_row, vlan_id=vlan
                )

        step = pending.task(_step())
        assert await _seen_waiting(pg_engine, step_name, step)
        await writer.commit()
        answer = await asyncio.wait_for(step, COORDINATION_TIMEOUT)

        row = await _own_row(session_factory, rid)
        if then == "claim_commits":
            assert answer is None
            assert (row.status, row.intended, row.attempts, row.last_error) == (
                "FAILED",
                "RELEASED",
                0,
                WIRING_STALE_BUILD_REASON,
            )
            assert row.claimed_until is None
        else:
            assert (answer.status, answer.intended) == ("RELEASED", "RELEASED")
            assert (row.status, row.last_error) == ("RELEASED", JOIN_LOST_ALLOCATION_RELEASED)
        assert h.calls == []
        await _assert_invariants(session_factory, h, before)
    finally:
        await pending.settle()
        await _cleanup(session_factory, h)
