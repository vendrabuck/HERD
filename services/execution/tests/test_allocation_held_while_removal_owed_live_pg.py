"""Postgres-live proof that a VLAN number is not assigned to another reservation while
a membership row of a previous holder still owes a removal from it (WIRE-VLAN-2,
WIRE-VLAN-4).

Invariant: while a row that is FAILED and intended RELEASED names allocation N1 of
reservation A, no other reservation in reach of N1 is assigned N1's number. Proven with
the real functions on PostgreSQL 16, on a ledger that already holds another
reservation's rows (an ACTIVE allocation with an ACTIVE member in the same component,
and a RELEASED allocation in another component with a row owing a removal on it), all
asserted unchanged:

  - A's failed leave (record_l2_failed, the apply's leave failure), then the per-pass
    check (_release_orphaned_allocations): N1 stays ACTIVE, and reservation B, whose
    preferred number is N1's, is assigned another number. Once A's removal is settled
    (release_l2_membership after a removal) and the per-pass check runs again, N1 is
    RELEASED and a later reservation preferring the number is assigned it.
  - A's own re-add after the failed leave finds N1 still ACTIVE (find_or_assign_allocation)
    and its join records the owed row ACTIVE on N1 again: one row, one allocation.
  - A's re-add fails, so the owed row becomes a pending join on N1, and another port's
    removal from N1 then succeeds: the four sequences of _held_allocation_stage.py,
    through the real reconcile, retry tick, teardown, and picker. N1 stays ACTIVE and its
    number is not assigned until the port is joined or removed.
  - The state an earlier release left (N1 already RELEASED, A's row still owing the
    removal): B is still assigned another number, from the picker alone.
  - The same with N1 listing no switch any more and its stored fabric id stale: the
    owing row's own switch puts the number in B's reach.
  - The race between the release's UPDATE and a failure write that first names N1 (a
    release-direction failure by key with no row of the port yet, the shape of a lost
    join's owed write): the failure committed before the UPDATE's statement keeps N1
    ACTIVE, since the guard is in that UPDATE's WHERE; the release committed first
    leaves N1 RELEASED with the row owing on it, and B is still assigned another
    number. Either order satisfies the invariant.
  - The same failure committed while the release, on a second connection, is seen
    waiting in pg_stat_activity on N1's row lock: N1 stays ACTIVE.
  - A failed leave of an ACTIVE member still uncommitted while the release runs: the
    release sees the member ACTIVE and releases nothing, and once the failure commits
    the row owes the removal on an N1 that is still ACTIVE.

Beside them, the query of the operations runbook that lists the VLANs that stay defined on a
switch (`left_definitions.sql`), on the same ledger.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema
of its own, created and committed for the test and dropped after, whose tables are built
from the models; in the gate's `_gate-pg-live-tests` phase the suite writes nothing to
the gate's execution schema (its only statements there are the scratch schemas' CREATE
and DROP and the schema check). The retry tick runs here, on the scratch schema alone, and
the foreign row that owes a removal is at the attempts cap, so no foreign row is driven.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from app.database import Base
from app.models.execution_run import ExecutionRun
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services.l2_membership_service import (
    record_l2_failed,
    record_l2_membership_active,
    release_l2_membership,
)
from app.services.nats_consumer import _release_orphaned_allocations
from app.services.vlan_service import (
    FabricResolver,
    _derive_vlan_id,
    find_or_assign_allocation,
    release_allocation_if_orphaned,
)
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.sql.dml import Update

from tests._held_allocation_stage import SEQUENCES, HeldStage
from tests._upstream_stub import StubUpstreamReader

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


EXECUTION_SCHEMA = "execution"
PORT = "0/0/1"
HELD_VLAN = 2201
# The retry tick selects no row with this many attempts, whatever the configured cap.
ABOVE_THE_CAP = 1_000_000


def _engine(schema: str, app_name: str | None = None):
    settings = {"search_path": schema, "lock_timeout": "5s"}
    if app_name is not None:
        settings["application_name"] = app_name
    return create_async_engine(PG_DSN, connect_args={"server_settings": settings})


def _reservation_preferring(vlan_id: int) -> uuid.UUID:
    while True:
        rid = uuid.uuid4()
        if _derive_vlan_id(str(rid)) == vlan_id:
            return rid


class _Ledger:
    """A scratch schema holding reservation A's port on one switch, and the foreign
    rows around it."""

    def __init__(self, engine, schema: str):
        self.engine = engine
        self.schema_name = schema
        self.sf = async_sessionmaker(engine, expire_on_commit=False)
        self.a = uuid.uuid4()
        self.sw = uuid.uuid4()
        self.far_sw = uuid.uuid4()
        self.fabric = uuid.uuid4()
        self.far_fabric = uuid.uuid4()

    def factory(self):
        sf = self.sf

        class _Ctx:
            async def __aenter__(self):
                self._s = sf()
                return self._s

            async def __aexit__(self, *args):
                await self._s.close()

        return lambda: _Ctx()

    def resolver(self) -> FabricResolver:
        answers = {str(self.sw): self.fabric, str(self.far_sw): self.far_fabric}

        async def fetch(switch_id: str) -> uuid.UUID:
            return answers[switch_id]

        return FabricResolver(fetch=fetch)

    async def alloc(self, vlan_id, *, status="ACTIVE", res=None, far=False, unlisted=False):
        """An allocation of A (or `res`) at the near or the far switch; `unlisted`: its
        stored fabric id is stale and it lists no switch."""
        async with self.sf() as s:
            va = VlanAssignment(
                reservation_id=res or self.a,
                fabric_id=self.far_fabric if far or unlisted else self.fabric,
                vlan_id=vlan_id,
                switch_device_ids=[] if unlisted else [str(self.far_sw if far else self.sw)],
                defined_switch_ids=[],
                created_switch_ids=[],
                status=status,
            )
            s.add(va)
            await s.commit()
            return va.id

    async def row(
        self, va, *, status="ACTIVE", intended="ACTIVE", res=None, far=False, port=PORT, attempts=2
    ):
        async with self.sf() as s:
            row = L2PortAssignment(
                reservation_id=res or self.a,
                vlan_assignment_id=va,
                switch_device_id=self.far_sw if far else self.sw,
                port=port,
                status=status,
                intended=intended,
                attempts=0 if status == "ACTIVE" else attempts,
                last_error=None if status == "ACTIVE" else "boom",
            )
            s.add(row)
            await s.commit()
            return row.id

    async def seed_foreign(self) -> None:
        """Reservation C: an ACTIVE allocation with an ACTIVE member on another port of
        the same switch (its number is in use in reach), and a RELEASED allocation in
        another component with a row owing a removal on it (out of reach)."""
        c = uuid.uuid4()
        live = await self.alloc(HELD_VLAN + 40, res=c)
        await self.row(live, res=c, port="0/0/9")
        far = await self.alloc(HELD_VLAN + 41, res=c, status="RELEASED", far=True)
        await self.row(
            far, res=c, status="FAILED", intended="RELEASED", far=True, attempts=ABOVE_THE_CAP
        )
        self.foreign_ids = {live, far}
        self.foreign_before = await self.foreign()

    async def foreign(self):
        async with self.sf() as s:
            rows = (
                await s.execute(
                    select(L2PortAssignment)
                    .where(L2PortAssignment.vlan_assignment_id.in_(self.foreign_ids))
                    .order_by(L2PortAssignment.id)
                )
            ).scalars()
            allocations = (
                await s.execute(
                    select(VlanAssignment)
                    .where(VlanAssignment.id.in_(self.foreign_ids))
                    .order_by(VlanAssignment.id)
                )
            ).scalars()
            return [
                (r.id, r.vlan_assignment_id, r.status, r.intended, r.attempts) for r in rows
            ] + [(v.id, v.vlan_id, v.status, v.released_at) for v in allocations]

    async def status(self, va):
        async with self.sf() as s:
            return (await s.get(VlanAssignment, va, populate_existing=True)).status

    async def get(self, row_id):
        async with self.sf() as s:
            return await s.get(L2PortAssignment, row_id, populate_existing=True)

    async def rows_of_a(self) -> list[tuple]:
        async with self.sf() as s:
            rows = (
                await s.execute(
                    select(L2PortAssignment).where(L2PortAssignment.reservation_id == self.a)
                )
            ).scalars()
            return [(r.status, r.intended, r.vlan_assignment_id) for r in rows]

    async def pick(self, res: uuid.UUID) -> tuple[uuid.UUID, int]:
        async with self.sf() as s:
            return await find_or_assign_allocation(
                s, str(res), self.fabric, [str(self.sw)], self.resolver()
            )

    async def per_pass_check(self, va):
        await _release_orphaned_allocations({va}, self.factory(), StubUpstreamReader())

    async def failed_leave(self, va):
        """A's leave of PORT from N1 failed, written as the apply writes it."""
        async with self.sf() as s:
            await record_l2_failed(
                s,
                self.a,
                va,
                self.sw,
                PORT,
                3,
                "remove_from_vlan failed: boom",
                intended="RELEASED",
            )

    async def settle_removal(self, va):
        async with self.sf() as s:
            assert await release_l2_membership(
                s, self.a, self.sw, PORT, expected_vlan_assignment_id=va
            )


@pytest.fixture
async def ledger():
    execution = _engine(EXECUTION_SCHEMA)
    await assert_connected_schema(execution, EXECUTION_SCHEMA)
    name = f"ledger_held_{uuid.uuid4().hex[:12]}"
    async with execution.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{name}"'))
    engine = _engine(name)
    try:
        await assert_connected_schema(engine, name)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        led = _Ledger(engine, name)
        await led.seed_foreign()
        yield led
        assert await led.foreign() == led.foreign_before
    finally:
        await engine.dispose()
        async with execution.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))
        await execution.dispose()


async def test_a_failed_leave_keeps_the_number_from_another_reservation_until_it_is_settled(
    ledger,
):
    n1 = await ledger.alloc(HELD_VLAN)
    rid = await ledger.row(n1)
    await ledger.failed_leave(n1)
    row = await ledger.get(rid)
    assert (row.status, row.intended, row.vlan_assignment_id) == ("FAILED", "RELEASED", n1)

    await ledger.per_pass_check(n1)
    assert await ledger.status(n1) == "ACTIVE"

    b = _reservation_preferring(HELD_VLAN)
    _b_va, b_vlan = await ledger.pick(b)
    assert b_vlan != HELD_VLAN

    await ledger.settle_removal(n1)
    await ledger.per_pass_check(n1)
    assert await ledger.status(n1) == "RELEASED"
    d = _reservation_preferring(HELD_VLAN)
    _d_va, d_vlan = await ledger.pick(d)
    assert d_vlan == HELD_VLAN


async def test_the_reservation_s_own_re_add_finds_its_allocation_and_takes_its_row_back(ledger):
    n1 = await ledger.alloc(HELD_VLAN)
    rid = await ledger.row(n1)
    await ledger.failed_leave(n1)
    await ledger.per_pass_check(n1)

    va, vlan = await ledger.pick(ledger.a)
    assert (va, vlan) == (n1, HELD_VLAN)
    async with ledger.sf() as s:
        joined = await record_l2_membership_active(s, ledger.a, n1, ledger.sw, PORT)
    assert joined.id == rid
    row = await ledger.get(rid)
    assert (row.status, row.intended, row.vlan_assignment_id) == ("ACTIVE", "ACTIVE", n1)
    async with ledger.sf() as s:
        mine = (
            await s.execute(select(VlanAssignment).where(VlanAssignment.reservation_id == ledger.a))
        ).scalars()
        assert [(v.id, v.status) for v in mine] == [(n1, "ACTIVE")]


@pytest.mark.parametrize("sequence", list(SEQUENCES))
async def test_a_failed_re_add_keeps_the_number_until_the_port_is_removed_or_joined(
    ledger, sequence
):
    await SEQUENCES[sequence](HeldStage(ledger.sf, HELD_VLAN))


@pytest.mark.parametrize("unlisted", [False, True], ids=["listed", "unlisted"])
async def test_a_number_an_earlier_release_left_under_an_owed_row_is_not_assigned(ledger, unlisted):
    n1 = await ledger.alloc(HELD_VLAN, status="RELEASED", unlisted=unlisted)
    await ledger.row(n1, status="FAILED", intended="RELEASED")

    b = _reservation_preferring(HELD_VLAN)
    _b_va, b_vlan = await ledger.pick(b)
    assert b_vlan != HELD_VLAN
    assert await ledger.status(n1) == "RELEASED"

    await ledger.settle_removal(n1)
    d = _reservation_preferring(HELD_VLAN)
    _d_va, d_vlan = await ledger.pick(d)
    assert d_vlan == HELD_VLAN


async def _release_with_a_failure_before_its_update(ledger, va) -> bool:
    """The guarded release of `va`, with the failure write committed in another session
    after the release took the row lock and right before its UPDATE statement runs."""
    async with ledger.sf() as s:
        real_execute = s.execute
        fired = []

        async def execute(statement, *args, **kwargs):
            if isinstance(statement, Update) and not fired:
                fired.append(True)
                await ledger.failed_leave(va)
            return await real_execute(statement, *args, **kwargs)

        s.execute = execute
        released = await release_allocation_if_orphaned(s, va)
    assert fired == [True]
    return released


@pytest.mark.parametrize("first", ["failure", "release"])
async def test_the_release_and_a_failure_write_in_either_order_keep_the_invariant(ledger, first):
    """Before: N1 ACTIVE and no row of A names it (a FAILED one would hold it already). A
    release-direction failure by key naming N1, as a lost join's owed write is, inserts a
    row owing a removal on it. Whichever commits first, B, preferring N1's number, is
    assigned another one while the row owes."""
    n1 = await ledger.alloc(HELD_VLAN)
    if first == "failure":
        released = await _release_with_a_failure_before_its_update(ledger, n1)
        assert released is False
        assert await ledger.status(n1) == "ACTIVE"
    else:
        async with ledger.sf() as s:
            assert await release_allocation_if_orphaned(s, n1) is True
        await ledger.failed_leave(n1)
        assert await ledger.status(n1) == "RELEASED"
    assert await ledger.rows_of_a() == [("FAILED", "RELEASED", n1)]

    b = _reservation_preferring(HELD_VLAN)
    _b_va, b_vlan = await ledger.pick(b)
    assert b_vlan != HELD_VLAN


async def _seen_waiting_on_a_lock(ledger, app_name: str, task: asyncio.Task) -> bool:
    """True once the connection named `app_name` waits on a lock; False when `task`
    ended without being seen waiting. Bounded at 10 seconds."""
    query = text(
        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
        "AND datname = current_database() AND application_name = :app"
    )
    for _ in range(500):
        async with ledger.engine.connect() as conn:
            if (await conn.execute(query, {"app": app_name})).scalar_one() >= 1:
                return True
        if task.done():
            return False
        await asyncio.sleep(0.02)
    return False


async def test_a_failure_committed_while_the_release_waits_on_the_row_lock_keeps_the_allocation(
    ledger,
):
    """Another connection holds N1's row lock, so the release waits in its lock
    statement. A row owing a removal on N1, the first to name it, is inserted and commits
    meanwhile. The UPDATE that follows the wait takes its snapshot after that commit, so
    it matches nothing: N1 stays ACTIVE and B is assigned another number."""
    n1 = await ledger.alloc(HELD_VLAN)
    app_name = f"held-release-{uuid.uuid4().hex[:8]}"
    engine = _engine(ledger.schema_name, app_name)

    async def release() -> bool:
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            return await release_allocation_if_orphaned(s, n1)

    try:
        async with ledger.engine.connect() as holder:
            await holder.execute(
                select(VlanAssignment.id).where(VlanAssignment.id == n1).with_for_update()
            )
            task = asyncio.create_task(release())
            assert await _seen_waiting_on_a_lock(ledger, app_name, task)
            await ledger.failed_leave(n1)
            await holder.rollback()
        assert await asyncio.wait_for(task, timeout=30) is False
    finally:
        await engine.dispose()
    assert await ledger.status(n1) == "ACTIVE"
    _b_va, b_vlan = await ledger.pick(_reservation_preferring(HELD_VLAN))
    assert b_vlan != HELD_VLAN


async def test_a_failed_leave_uncommitted_while_the_release_runs_keeps_the_allocation(ledger):
    """The other half of the race: A's member goes from ACTIVE to owing in one write.
    While that write is uncommitted the release sees the member ACTIVE and releases
    nothing; after its commit the row owes the removal on an N1 that is still ACTIVE."""
    n1 = await ledger.alloc(HELD_VLAN)
    rid = await ledger.row(n1)
    async with ledger.sf() as writer:
        row = await writer.get(L2PortAssignment, rid)
        row.status, row.intended = "FAILED", "RELEASED"
        await writer.flush()
        async with ledger.sf() as s:
            assert await release_allocation_if_orphaned(s, n1) is False
        await writer.commit()
    assert await ledger.status(n1) == "ACTIVE"
    await ledger.per_pass_check(n1)
    assert await ledger.status(n1) == "ACTIVE"
    _b_va, b_vlan = await ledger.pick(_reservation_preferring(HELD_VLAN))
    assert b_vlan != HELD_VLAN


async def _left_definitions(ledger) -> list[tuple[int, str]]:
    """What the runbook's query lists on the scratch schema;
    `tests/unit/test_housekeeping_queries.py` holds the file to the runbook."""
    query = Path(__file__).with_name("left_definitions.sql").read_text()
    query = re.sub(r"\bexecution\.(?=[a-z])", f'"{ledger.schema_name}".', query)
    async with ledger.engine.connect() as conn:
        return [(r.vlan_id, r.switch_id) for r in await conn.exec_driver_sql(query)]


async def test_the_query_of_the_runbook_lists_the_vlans_that_stay_defined(ledger):
    """The number is listed for a switch HERD created the VLAN on and has no delete of, once
    no live allocation and no unreleased row has it in use there."""

    async def listed():
        return await _left_definitions(ledger)

    left = await ledger.alloc(HELD_VLAN, status="RELEASED")
    assert await listed() == []
    now = datetime.now(timezone.utc)
    async with ledger.sf() as s:
        row = await s.get(VlanAssignment, left)
        row.created_switch_ids, row.released_at = [str(ledger.sw)], now
        await s.commit()
    assert await listed() == [(HELD_VLAN, str(ledger.sw))]
    owed = await ledger.row(left, status="FAILED", intended="RELEASED")
    assert await listed() == []
    async with ledger.sf() as s:
        (await s.get(L2PortAssignment, owed)).status = "RELEASED"
        await s.commit()
    await ledger.alloc(HELD_VLAN, res=uuid.uuid4(), far=True)
    assert await listed() == [(HELD_VLAN, str(ledger.sw))]
    await ledger.alloc(HELD_VLAN, res=uuid.uuid4())
    assert await listed() == []


@pytest.mark.parametrize(
    ("minutes", "status", "dry_run", "still"),
    [
        (1, "SUCCESS", False, False),
        (1, "SUCCESS", True, True),
        (1, "FAILED", False, True),
        (-1, "SUCCESS", False, True),
    ],
    ids=["deleted", "a_dry_run", "a_failed_delete", "deleted_before"],
)
async def test_the_query_of_the_runbook_leaves_out_a_vlan_deleted_since(
    ledger, minutes, status, dry_run, still
):
    """A successful `delete_vlan` run on the switch after the release, a dry run apart, takes
    the number off the list."""
    now = datetime.now(timezone.utc)
    left = await ledger.alloc(HELD_VLAN, status="RELEASED")
    async with ledger.sf() as s:
        row = await s.get(VlanAssignment, left)
        row.created_switch_ids, row.released_at = [str(ledger.sw)], now
        s.add(
            ExecutionRun(
                device_id=ledger.sw,
                driver_id=uuid.uuid4(),
                driver_sha256="sha",
                action="delete_vlan",
                status=status,
                user_id=uuid.UUID(int=0),
                input_params={"method_kwargs": {"vlan_id": HELD_VLAN}, "dry_run": dry_run},
                initiator="wiring",
                created_at=now + timedelta(minutes=minutes),
            )
        )
        await s.commit()
    assert bool(await _left_definitions(ledger)) is still
