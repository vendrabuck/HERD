"""Postgres-live proof that a port that is joined keeps its VLAN number counted as in use on its
own switch, whatever its allocation's list of switches says (WIRE-VLAN-2, WIRE-VLAN-11).

Proven with the real functions on PostgreSQL 16:

  - every line of the table of `_joined_number_stage.py`: the picker's preferred and lowest free
    number, the release's check, and what ends the count;
  - the passes of that stage through the consumer's handler and the teardown, the driver
    simulated;
  - a join recorded on another engine before the picker's first read, or between its first read
    and the one under the allocation lock, is counted; one recorded before a release's check
    keeps the VLAN on the switch;
  - a joined port whose removal fails, and an owed removal whose port joins again, between the
    picker's reads: the number stays counted;
  - two saves at the same moment beside a joined port, many rounds: two numbers, neither of them
    the port's;
  - what the picker costs with 10,000 joined rows: its statements, the results of the read of the
    rows (one for each allocation and switch, not one for each row), and the switches it asks
    cabling for.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema of its
own, whose tables are built from the models and which also holds another reservation's rows (a
member, and a removal at the attempts cap that no pass selects), asserted unchanged.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.vlan_assignment import VlanAssignment
from app.services import vlan_service
from app.services.l2_membership_service import record_l2_failed, record_l2_membership_active
from app.services.vlan_service import FabricResolver, find_or_assign_allocation
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import delete, event, insert, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._held_allocation_stage import P1, P2, P3, reservation_preferring
from tests._joined_number_stage import (
    ENDS,
    REACHES,
    TABLE,
    JoinedStage,
    N,
    a_line_of_the_reservation_s_own,
    a_line_of_the_table,
    a_release_after_the_port_has_left,
    a_release_beside_a_joined_port,
    a_save_takes_a_number_that_is_not_counted,
    before_the_lock,
)
from tests._two_connections import engine_on, rows_of_reservation, seed_foreign

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


ROUNDS = 25


@pytest.fixture
async def schema():
    async with scratch_schema(PG_DSN, Base.metadata, "joined") as name:
        yield name


@pytest.fixture
async def makers(schema):
    """Two session makers, on an engine each."""
    engines = [engine_on(PG_DSN, schema) for _ in range(2)]
    try:
        await assert_connected_schema(engines[0], schema)
        both = [async_sessionmaker(e, expire_on_commit=False) for e in engines]
        foreign = await seed_foreign(both[0])
        before = await rows_of_reservation(both[0], foreign)
        assert len(before) == 3
        yield both
        assert await rows_of_reservation(both[0], foreign) == before
    finally:
        for engine in engines:
            await engine.dispose()


class _Stage(JoinedStage):
    """`JoinedStage` that keeps the rows it did not write."""

    async def clear(self) -> None:
        async with self.sessions() as s:
            for model in (L2PortAssignment, VlanAssignment, ReservationWiringState):
                await s.execute(delete(model).where(model.reservation_id.not_in(self.foreign)))
            await s.commit()


@pytest.fixture
async def stage(makers):
    staged = _Stage(makers[0])
    async with makers[0]() as s:
        staged.foreign = list(await s.scalars(select(VlanAssignment.reservation_id)))
    return staged


@pytest.mark.parametrize("how", REACHES)
async def test_what_keeps_a_number_counted_on_a_switch(stage, how):
    for line in TABLE:
        try:
            await a_line_of_the_table(stage, line, how)
            await a_line_of_the_reservation_s_own(stage, line, how)
        except AssertionError as exc:
            raise AssertionError(line) from exc


@pytest.mark.parametrize("cable", [False, True], ids=["cable_removed", "cable_there"])
async def test_a_save_takes_a_number_that_is_not_counted(stage, cable):
    await a_save_takes_a_number_that_is_not_counted(stage, cable=cable)


@pytest.mark.parametrize("ends", ENDS)
async def test_a_release_leaves_the_vlan_of_a_joined_port(stage, ends):
    await a_release_beside_a_joined_port(stage, ends)


async def test_a_release_deletes_the_vlan_once_the_port_has_left(stage):
    await a_release_after_the_port_has_left(stage)


# --- a second writer between the reads ---


async def _record_join(stage, sessions) -> None:
    async with sessions() as s:
        row = await record_l2_membership_active(s, stage.a, stage.n1, stage.s1, P1)
    assert row.status == "ACTIVE"


async def _not_joined(stage, **values) -> None:
    """The cable to S1 is gone, and P1's row on N1 is not ACTIVE but as `values` say."""
    row_id = await stage.joined(cable=False)
    async with stage.sessions() as s:
        row = await s.get(L2PortAssignment, row_id)
        for name, value in values.items():
            setattr(row, name, value)
        await s.commit()


SETTLED = {"status": "RELEASED", "intended": "RELEASED"}
STARTED = {"status": "FAILED", "last_error": "join started"}


@pytest.mark.parametrize("when", ["before_the_first_read", "before_the_read_under_the_lock"])
async def test_a_join_recorded_before_the_read_is_counted(stage, makers, when):
    await _not_joined(stage, **SETTLED)
    if when == "before_the_first_read":
        await _record_join(stage, makers[1])
        number = await stage.assigned(reservation_preferring(N))
    else:
        with before_the_lock(lambda: _record_join(stage, makers[1])):
            number = await stage.assigned(reservation_preferring(N))
    assert number != N


async def test_a_join_recorded_before_the_release_s_check_keeps_the_vlan(stage, makers):
    await _not_joined(stage, **SETTLED)
    assert not await stage.left_by_a_release()
    await _record_join(stage, makers[1])
    assert await stage.left_by_a_release()


async def test_a_started_join_keeps_the_vlan_before_and_after_its_record(stage, makers):
    await _not_joined(stage, **STARTED)
    assert await stage.left_by_a_release()
    assert await stage.assigned(reservation_preferring(N)) != N
    await _record_join(stage, makers[1])
    assert await stage.left_by_a_release()


@pytest.mark.parametrize("change", ["the_removal_fails", "the_port_joins_again"])
async def test_a_row_that_changes_between_the_reads_stays_counted(stage, makers, change):
    """The row goes from joined to owing its removal, or back, on another engine: each of the
    picker's reads finds it in one of the two states."""
    row_id = await stage.joined(cable=False)

    async def _fails():
        async with makers[1]() as s:
            await record_l2_failed(
                s, stage.a, stage.n1, stage.s1, P1, 1, "boom", intended="RELEASED"
            )

    if change == "the_port_joins_again":
        await _fails()
        assert (await stage.row(row_id))[:2] == ("FAILED", "RELEASED")
    step = _fails if change == "the_removal_fails" else lambda: _record_join(stage, makers[1])
    with before_the_lock(step):
        assert await stage.assigned(reservation_preferring(N)) != N
    now = ("FAILED", "RELEASED") if change == "the_removal_fails" else ("ACTIVE", "ACTIVE")
    assert (await stage.row(row_id))[:2] == now


async def test_two_saves_at_once_beside_a_joined_port(stage, makers):
    for _ in range(ROUNDS):
        await stage.joined(cable=False)
        savers = []
        for sessions, port in zip(makers, (P2, P3), strict=True):
            saver = _Stage(sessions)
            saver.s1, saver.fabrics = stage.s1, stage.fabrics
            saver._drivers = stage._drivers
            savers.append((saver, port))
        with stage.switches():
            await asyncio.gather(
                *(asyncio.create_task(saver.commit(port)) for saver, port in savers)
            )
        numbers = [await saver.allocations(saver.a) for saver, _port in savers]
        assert [len(found) for found in numbers] == [1, 1]
        assert len({N, *(found[0][0] for found in numbers)}) == 3
        await stage.clear()


# --- the cost ---

JOINED_ROWS, ALLOCATIONS, SWITCHES = 10_000, 1_000, 8
# Two reads before the lock and two under it, the lock, the insert, and the refresh after it.
STATEMENTS = 7


async def test_the_picker_with_ten_thousand_joined_rows(stage, makers):
    """10,000 joined rows on 1,000 allocations, each on two of a component's eight switches,
    which it lists, and one more on a switch its allocation does not list. The picker sends
    the statements it sends for an empty ledger, and reads one result for each allocation and
    switch; the switch no allocation lists is the one lookup the rows add."""
    component = [str(uuid.UUID(int=n + 1)) for n in range(SWITCHES)]
    stored, here = uuid.uuid4(), uuid.uuid4()
    unlisted = str(uuid.uuid4())
    allocations, rows = [], []
    for n in range(ALLOCATIONS):
        listed = [component[n % SWITCHES], component[(n + 1) % SWITCHES]]
        allocations.append(
            {
                "id": uuid.uuid4(),
                "reservation_id": uuid.uuid4(),
                "fabric_id": stored,
                "vlan_id": 1_000 + n,
                "switch_device_ids": listed,
                "defined_switch_ids": [],
                "created_switch_ids": [],
                "status": "ACTIVE",
            }
        )
        for k in range(JOINED_ROWS // ALLOCATIONS):
            rows.append((allocations[-1], listed[k % 2], f"{n}/{k}"))
    rows.append((allocations[0], unlisted, "0/x"))
    async with stage.sessions() as s:
        await s.execute(insert(VlanAssignment), allocations)
        await s.execute(
            insert(L2PortAssignment),
            [
                {
                    "id": uuid.uuid4(),
                    "reservation_id": va["reservation_id"],
                    "vlan_assignment_id": va["id"],
                    "switch_device_id": uuid.UUID(switch),
                    "port": port,
                    "status": "ACTIVE",
                    "intended": "ACTIVE",
                    "attempts": 0,
                }
                for va, switch, port in rows
            ],
        )
        await s.commit()

    asked: list[str] = []

    async def _fabric(switch_id: str) -> uuid.UUID:
        asked.append(switch_id)
        return here if switch_id == unlisted else uuid.uuid5(here, "elsewhere")

    sent: list[str] = []
    engine = makers[0].kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", record := lambda *a: sent.append(a[2]))
    try:
        async with stage.sessions() as s:
            _va, number = await find_or_assign_allocation(
                s, reservation_preferring(1_000), here, [unlisted], FabricResolver(fetch=_fabric)
            )
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert number == 2, "1000 is joined on the switch, though its allocation lists others"
    assert len(sent) == STATEMENTS, sent
    # The other reservation of the schema has a joined row and an owed removal, on a switch each.
    assert sorted(set(asked)) == sorted(asked) and len(asked) == SWITCHES + 1 + 2
    # What PostgreSQL answers the read of the rows, not only what the function makes of it.
    pairs, asking = 2 * ALLOCATIONS + 1 + 2, uuid.uuid4()
    reads: list[tuple] = []
    loaded: list[VlanAssignment] = []
    event.listen(engine, "before_cursor_execute", read := lambda *a: reads.append(a[2:4]))
    event.listen(VlanAssignment, "load", load := lambda target, _context: loaded.append(target))
    try:
        async with stage.sessions() as s:
            assert len(await vlan_service._numbers_kept_by_rows(s, asking)) == pairs
    finally:
        event.remove(engine, "before_cursor_execute", read)
        event.remove(VlanAssignment, "load", load)
    assert loaded == [], "no allocation is RELEASED, so none is loaded"
    ((statement, parameters),) = reads
    async with stage.sessions() as s:
        counted = await (await s.connection()).exec_driver_sql(
            f"SELECT count(*) FROM ({statement}) AS answered", parameters
        )
        assert counted.scalar_one() == pairs
