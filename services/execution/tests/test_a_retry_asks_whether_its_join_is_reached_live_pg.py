"""Postgres-live proof that a retry's join asks whether the allocation its row names still
reaches the switch, and moves when it does not (WIRE-RETRY-32).

Proven with the real functions on PostgreSQL 16, the retry and the pass beside it on an engine
each:

  - every state of `_reach_stage.STATES`, through the tick and the manual retry: which number
    the port is joined in, the driver calls, and the port's rows after;
  - a save, the end of the reservation, and another retry, each run whole at three points of a
    retry whose join moves: after the question, after the move, and inside the join; and a
    save that read the port's rows before the move and acts after it;
  - two retries, and a save and a retry, begun at the same moment on such a row, many rounds:
    the port is joined once, in a number that reaches the switch, and no row is lost;
  - the move held at its commit while the start of a save's join waits for the port's rows, and
    the other way round, and a move that waits for the release of the port's other join: the
    second one reads what the first one wrote.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema of its
own, whose tables are built from the models and which also holds another reservation's rows (a
member, and a removal at the attempts cap that no pass selects), asserted unchanged.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio

import pytest
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.vlan_assignment import VlanAssignment
from app.services.l1_assignment_service import hold_wiring_state
from app.services.l2_join_numbers import move_pending_join
from app.services.l2_join_start import start_l2_join
from app.services.l2_membership_service import (
    JOIN_MOVED_PENDING_REMOVAL,
    release_l2_membership,
)
from app.services.wiring_claim import WiringRowClaims
from app.services.wiring_due import JOIN_STARTED
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._held_allocation_stage import P1
from tests._one_pass_stage import LONG_AGO, RETRY
from tests._reach_stage import (
    ATTEMPTS,
    JOIN,
    MOVED_JOINS,
    NEW,
    OLD,
    OTHERS,
    OWED,
    REASON,
    REMOVAL,
    STATES,
    STOPS,
    ReachStage,
    a_retry_joins_on_what_reaches_the_switch,
    a_save_that_read_the_rows_before_the_move,
    another_pass_beside_a_moving_join,
)
from tests._two_connections import engine_on, one_after_the_other, rows_of_reservation, seed_foreign

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


ROUNDS = 25
CUT = "the_cable_was_removed"


@pytest.fixture
async def schema():
    async with scratch_schema(PG_DSN, Base.metadata, "reach") as name:
        yield name


@pytest.fixture
async def makers(schema):
    """A session maker of each pass, on an engine of its own."""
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


async def _staged(makers) -> ReachStage:
    staged = ReachStage(makers[0])
    staged.maker_of[RETRY] = makers[1]
    async with makers[0]() as s:  # so no first write of the state is waited for
        await hold_wiring_state(s, staged.a)
        await s.commit()
    return staged


@pytest.fixture
async def stage(makers):
    return await _staged(makers)


@pytest.mark.parametrize("channel", ["tick", "manual"])
@pytest.mark.parametrize("state", STATES)
async def test_a_retry_joins_on_what_reaches_the_switch(stage, state, channel):
    await a_retry_joins_on_what_reaches_the_switch(stage, state, channel)


@pytest.mark.parametrize("stop", STOPS)
@pytest.mark.parametrize("other", OTHERS)
async def test_another_pass_beside_a_moving_join(stage, other, stop):
    await another_pass_beside_a_moving_join(stage, other, stop)


@pytest.mark.parametrize("join", MOVED_JOINS)
async def test_a_save_that_read_the_rows_before_the_move_drops_the_port(stage, join):
    await a_save_that_read_the_rows_before_the_move(stage, join)


@pytest.mark.parametrize("beside", ["a_retry", "a_save"])
async def test_two_passes_at_once_join_the_port_once(makers, beside):
    for _ in range(ROUNDS):
        stage = await _staged(makers)
        await stage.before(CUT)
        with stage.switches():
            other = stage.by_hand() if beside == "a_retry" else stage.commit(*stage.wanted)
            await asyncio.gather(asyncio.create_task(stage.retry()), asyncio.create_task(other))
            joins = [call[1:] for call in stage.driven if call[1] == "add_to_vlan"]
            assert joins == [("add_to_vlan", P1, NEW)]
            assert await stage.numbers_of() == {NEW}
            if not await stage.stamped():
                await stage.commit(*stage.wanted)
            await stage.finish()
        async with makers[0]() as s:
            for model in (L2PortAssignment, VlanAssignment, ReservationWiringState):
                await s.execute(delete(model).where(model.reservation_id == stage.a))
            await s.commit()


class _On:
    """A session maker that hands out the session it was given, and leaves it open; its rows
    stay loaded over a commit, as the service's do."""

    def __init__(self, db):
        self.db = db
        db.sync_session.expire_on_commit = False

    def __call__(self):
        return self

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *args):
        return None


@pytest.mark.parametrize("first", ["the_move", "the_start"])
async def test_the_move_and_a_save_s_start_wait_for_each_other(makers, schema, stage, first):
    """Both end with one join on the new allocation and one owed removal, whichever wrote
    first, and the second one leaves the first one's rows as they are."""
    row_id = await stage.before(CUT)
    va = await stage.allocation(NEW, apart=True)
    async with makers[0]() as s:
        read = await s.get(L2PortAssignment, row_id)

    async def _move(db):
        return await move_pending_join(_On(db), read, va, claims=WiringRowClaims())

    async def _start(db):
        return await start_l2_join(db, stage.a, va, stage.s1, P1, claims=WiringRowClaims())

    parties = (_move, _start) if first == "the_move" else (_start, _move)
    one, two = await one_after_the_other(PG_DSN, makers[0], schema, *parties)
    rows = await stage.rows()
    assert rows[0] == OWED and rows[1][:3] == (*JOIN, NEW) and len(rows) == 2
    if first == "the_move":
        assert (one, two.row_id) == (True, row_id), "the start is on the row that moved"
        assert rows[1][3:] == (ATTEMPTS, JOIN_STARTED)
    else:
        assert one.row_id != row_id and two is False
        assert rows[1][3:] == (0, JOIN_STARTED)


async def test_a_move_that_waits_for_the_release_of_the_port_s_other_join_reads_it(
    makers, schema, stage
):
    """The port's pending join on the new allocation is released while the move waits for it:
    there is none that stands for the row read, which moves itself."""
    row_id = await stage.before(CUT)
    va, there = await stage.beside("ACTIVE", attempts=0, last_error="other")
    async with makers[0]() as s:
        read = await s.get(L2PortAssignment, row_id)

    async def _release(db):
        return await release_l2_membership(
            db, stage.a, stage.s1, P1, expected_vlan_assignment_id=va, removal_driven=False
        )

    async def _move(db):
        return await move_pending_join(_On(db), read, va, claims=WiringRowClaims())

    released, moved = await one_after_the_other(PG_DSN, makers[0], schema, _release, _move)
    assert released.id == there and moved is True
    assert await stage.rows() == [OWED, (*JOIN, NEW, ATTEMPTS, REASON)]


async def test_a_move_that_waits_for_a_start_that_parks_the_port_s_other_join(
    makers, schema, stage
):
    """The port has a second pending join, older, on a third allocation. A save's start parks
    that one and inserts its own row on the new allocation while the move waits for the port's
    rows. The row the move read is as it was, and the new one is not among those it waited for:
    the database refuses the move, which answers False and leaves the rows as the start did."""
    row_id = await stage.before(CUT)
    va = await stage.allocation(NEW, apart=True)
    third = await stage.allocation(NEW + 1, apart=True)
    await stage.seed_row(P1, status="FAILED", vlan_assignment_id=third, created_at=LONG_AGO)
    async with makers[0]() as s:
        read = await s.get(L2PortAssignment, row_id)

    async def _start(db):
        return await start_l2_join(db, stage.a, va, stage.s1, P1, claims=WiringRowClaims())

    async def _move(db):
        return await move_pending_join(_On(db), read, va, claims=WiringRowClaims())

    started, moved = await one_after_the_other(PG_DSN, makers[0], schema, _start, _move)
    assert started.row_id != row_id and moved is False
    assert await stage.rows() == [
        (*JOIN, OLD, ATTEMPTS, REASON),
        (*JOIN, NEW, 0, JOIN_STARTED),
        (*REMOVAL, NEW + 1, 0, JOIN_MOVED_PENDING_REMOVAL),
    ]
