"""A port that is joined keeps its VLAN number counted as in use on its own switch, whatever its
allocation's list of switches says (WIRE-VLAN-2, WIRE-VLAN-11). On SQLite; the same table and the
same passes run on PostgreSQL 16 in test_a_joined_port_keeps_its_number_counted_live_pg.py. The
table, the switches, and the cables are `_joined_number_stage`.

- Every state of an allocation and of its row: whether the picker counts the number, preferred or
  the lowest free, whether a release leaves the VLAN on the switch, and that nothing is counted
  once the row is settled.
- The reservation's own rows keep no number from it.
- Through the consumer's handler and the teardown: a save beside a joined port, the release of
  another allocation of the number, and what ends the count.
"""

import uuid

import pytest
from app.database import Base
from app.models.vlan_assignment import VlanAssignment
from app.services import vlan_service
from app.services.vlan_service import VLAN_MIN, find_superseding_allocation
from app.services.wiring.upstream import TransientUpstreamError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._held_allocation_stage import P2, P3, reservation_preferring
from tests._joined_number_stage import (
    ENDS,
    OWED_ENDS,
    REACHES,
    ROWS,
    S1,
    S3,
    TABLE,
    JoinedStage,
    N,
    a_count_that_outlives_the_join,
    a_line_of_the_reservation_s_own,
    a_line_of_the_table,
    a_release_after_the_port_has_left,
    a_release_beside_a_joined_port,
    a_save_takes_a_number_that_is_not_counted,
    before_the_lock,
    line_id,
)

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
Sessions = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture
async def stage():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield JoinedStage(Sessions)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def test_the_table_has_every_state_once():
    states = {
        (status, reaches, row, switch)
        for status in ("ACTIVE", "RELEASED")
        for reaches in (True, False)
        for row, switch in [("none", None), *((r, s) for r in ROWS for s in (S1, S3))]
    }
    assert {line[:4] for line in TABLE} == states
    assert len(TABLE) == len(states)


@pytest.mark.parametrize("how", REACHES)
@pytest.mark.parametrize("line", TABLE, ids=line_id)
async def test_what_keeps_a_number_counted_on_a_switch(stage, line, how):
    await a_line_of_the_table(stage, line, how)


@pytest.mark.parametrize("how", REACHES)
@pytest.mark.parametrize("line", TABLE, ids=line_id)
async def test_a_reservation_s_own_row_keeps_no_number_from_it(stage, line, how):
    await a_line_of_the_reservation_s_own(stage, line, how)


@pytest.mark.parametrize("cable", [False, True], ids=["cable_removed", "cable_there"])
async def test_a_save_takes_a_number_that_is_not_counted(stage, cable):
    await a_save_takes_a_number_that_is_not_counted(stage, cable=cable)


@pytest.mark.parametrize("ends", ENDS)
async def test_a_release_leaves_the_vlan_of_a_joined_port(stage, ends):
    await a_release_beside_a_joined_port(stage, ends)


@pytest.mark.parametrize("ends", OWED_ENDS)
async def test_the_count_ends_when_an_owed_removal_is_settled(stage, ends):
    await a_count_that_outlives_the_join(stage, ends)


async def test_a_release_deletes_the_vlan_once_the_port_has_left(stage):
    await a_release_after_the_port_has_left(stage)


async def test_the_switch_of_many_joined_ports_is_answered_and_asked_for_once(stage):
    """Four ports joined on one switch that their allocation does not list: the read answers the
    switch once, and cabling is asked for it once."""
    line = ("ACTIVE", False, "joined", S1)
    stage.cut()
    owner = str(uuid.uuid4())
    row_id = await stage.put(line, how="by_a_switch_it_lists", res=owner)
    _status, _intended, allocation = await stage.row(row_id)
    for port in (P2, P3, "0/0/4"):
        await stage.seed_row(port, vlan_assignment_id=allocation, reservation_id=uuid.UUID(owner))
    async with stage.sessions() as s:
        kept = await vlan_service._numbers_kept_by_rows(s, uuid.uuid4())
    assert kept == [(N, uuid.UUID(stage.s1), None)]
    stage.asked.clear()
    assert await stage.assigned(reservation_preferring(N), switch=stage.s2) == N
    # The component's own switch, the one the allocation lists, and the ports' own.
    assert sorted(stage.asked) == sorted([stage.s2, stage.s3, stage.s1])


async def test_a_number_that_is_counted_already_asks_for_no_switch(stage):
    """The allocation reaches S1 itself, so its number is counted before its joined port's switch
    would be asked for."""
    await stage.put(TABLE[2], how="by_a_switch_it_lists", res=str(uuid.uuid4()))
    stage.asked.clear()
    assert await stage.assigned(reservation_preferring(N)) != N
    assert stage.s3 not in stage.asked and stage.s2 in stage.asked


async def test_every_joined_port_s_number_is_counted(stage):
    """Three allocations, each with a port joined on S1: the oldest reaches S1 and the other two
    do not. All three numbers are counted, whichever is asked first."""
    stage.cut()
    lines = [("ACTIVE", reaches, "joined", S1) for reaches in (True, False, False)]
    for number, line in enumerate(lines, start=VLAN_MIN):
        await stage.put(line, how="by_its_stored_fabric", vlan=number, res=str(uuid.uuid4()))
    for number in range(VLAN_MIN, VLAN_MIN + 3):
        assert await stage.assigned(reservation_preferring(number)) == VLAN_MIN + 3


async def test_a_released_allocation_s_lists_are_read_again_under_the_lock(stage):
    """The row is on a switch out of reach, and its RELEASED allocation reached the component by
    a switch that a release trims from its lists between the picker's two reads: the read under
    the lock sees the lists as they are, so the number is not counted."""
    line = ("RELEASED", True, "joined", S3)
    row_id = await stage.put(line, how="by_a_switch_it_lists", res=str(uuid.uuid4()))
    _status, _intended, allocation = await stage.row(row_id)
    asking = reservation_preferring(N)
    assert await stage.assigned(asking) != N
    with before_the_lock(lambda: stage.alter(allocation, switch_device_ids=[])):
        assert await stage.assigned(asking) == N


async def test_a_joined_port_s_switch_with_no_answer_assigns_nothing(stage):
    """Cabling does not answer for the switch of a joined port that its allocation does not
    list: no number is chosen on a guess."""
    line = ("ACTIVE", False, "joined", S1)
    await stage.put(line, how="by_a_switch_it_lists", res=str(uuid.uuid4()))
    real = stage.fabric_id

    async def _no_answer(switch_id):
        if str(switch_id) == stage.s1:
            raise TransientUpstreamError("no answer")
        return await real(switch_id)

    stage.fabric_id = _no_answer
    asking = reservation_preferring(N)
    with pytest.raises(TransientUpstreamError):
        await stage.assigned(asking, switch=stage.s2)
    assert await stage.allocations(asking) == []


async def test_a_row_on_the_released_allocation_itself_stops_no_delete(stage):
    """A row may owe its removal on the allocation that is released, when the release came first.
    It is not a row of another allocation, so the VLAN is deleted."""
    line = ("RELEASED", True, "owes_its_removal", S1)
    row_id = await stage.put(line, how="by_its_stored_fabric")
    _status, _intended, allocation = await stage.row(row_id)
    async with stage.sessions() as s:
        released = await s.get(VlanAssignment, allocation)
        assert await find_superseding_allocation(s, released, [stage.s1], stage.resolver()) is None


async def test_a_release_with_a_joined_port_on_the_switch_asks_cabling_nothing(stage):
    line = ("ACTIVE", False, "joined", S1)
    await stage.put(line, how="by_a_switch_it_lists", res=str(uuid.uuid4()))
    stage.asked.clear()
    assert await stage.left_by_a_release()
    assert stage.asked == []
