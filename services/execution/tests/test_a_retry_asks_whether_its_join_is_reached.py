"""A retry's join asks the question a save's join asks of the allocation its row names: is it
ACTIVE, and does it reach the switch on the cables as they are (WIRE-RETRY-32). Through the
real tick, the manual retry, and its route, on SQLite; the same tables run on PostgreSQL 16 in
test_a_retry_asks_whether_its_join_is_reached_live_pg.py. The states and the cables are
`_reach_stage`.

- Reached: the port is joined on the row's own allocation, with the same driver calls as ever.
- Not reached: the row goes to the allocation the reservation is assigned there, with its
  attempts and its reason, and a row in its place owes the removal from the number it left.
- No answer from cabling, or one of another shape: no join is driven and nothing is written on
  its row. A removal needs no answer.
"""

import asyncio
import functools
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from app.config import settings
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import nats_consumer, vlan_service, wiring_retry_service
from app.services.l2_join_numbers import move_pending_join
from app.services.l2_membership_service import JOIN_STARTED
from app.services.ledger_live_key import LiveRowWriteRefused
from app.services.wiring.upstream import TransientUpstreamError
from app.services.wiring_claim import WiringRowClaims
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._held_allocation_stage import P1, P2, P3, reservation_preferring
from tests._one_pass_stage import LONG_AGO, RETRY
from tests._reach_stage import (
    ATTEMPTS,
    JOIN,
    LOST_ANSWERS,
    MEMBER,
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
    after_the_move,
    after_the_question,
    another_pass_beside_a_moving_join,
    no_number,
)
from tests._started_join_stage import ProcessEnded

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
Sessions = async_sessionmaker(test_engine, expire_on_commit=False)
CHANNELS = ("tick", "manual")
CUT = "the_cable_was_removed"


@pytest.fixture
async def stage():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield ReachStage(Sessions)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


# --- which allocation the port is joined on ---


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("state", STATES)
async def test_a_retry_joins_on_what_reaches_the_switch(stage, state, channel):
    await a_retry_joins_on_what_reaches_the_switch(stage, state, channel)


async def test_a_join_that_is_reached_stays_beside_an_older_allocation_that_is_too(stage):
    """A save joins a port on the oldest allocation that reaches the switch, and a retry on the
    one its row names while that one does."""
    await stage.before("reached_by_the_stored_fabric")
    await stage.beside_n1(NEW, older=True)
    with stage.switches():
        await stage.drive("tick")
    assert await stage.rows() == [(*MEMBER, OLD, ATTEMPTS, None)]


async def test_only_the_join_that_is_not_reached_moves(stage):
    """Two ports of one switch: P1's allocation does not reach it, and P3's does, beside an
    older one that P1 is assigned."""
    await stage.before(CUT)
    await stage.beside_n1(NEW, older=True)
    younger = await stage.allocation(NEW + 1, apart=True)
    await stage.seed_row(P3, status="FAILED", vlan_assignment_id=younger)
    stage.wanted = (*stage.wanted, P3)
    with stage.switches():
        await stage.drive("tick")
    assert await stage.rows() == [OWED, (*MEMBER, NEW, ATTEMPTS, None)]
    assert await stage.rows(P3) == [(*MEMBER, NEW + 1, 0, None)]


@pytest.mark.parametrize("channel", CHANNELS)
async def test_every_join_that_is_not_reached_moves(stage, channel):
    """Two ports of one switch wait on the allocation that does not reach it."""
    await stage.before(CUT)
    await stage.seed_row(P3, status="FAILED", attempts=ATTEMPTS, last_error=REASON)
    stage.wanted = (*stage.wanted, P3)
    with stage.switches():
        await stage.drive(channel)
    for port in (P1, P3):
        assert await stage.rows(port) == [OWED, (*MEMBER, NEW, ATTEMPTS, None)]


async def test_the_cable_goes_and_comes_back_between_two_ticks(stage, caplog):
    """The join moves while the cable is gone and fails, and one line in the log names the
    allocation it left; with the cable back it stays where it is, and the port is out of the
    number it left."""
    await stage.before(CUT)
    stage.refuse = {(stage.s1, "add_to_vlan")}
    with stage.switches():
        await stage.drive("tick")
        (owed, join) = await stage.rows()
        assert owed == OWED
        assert join[:3] == (*JOIN, NEW) and join[3] > ATTEMPTS
        moved = [r for r in caplog.records if getattr(r, "action", "") == "l2_moved_join_parked"]
        assert [r.vlan_assignment_id for r in moved] == [str(stage.n1)]
        stage.cable()
        stage.refuse = set()
        driven, _ = await stage.drive("tick")
        assert driven[1:3] == [("remove_from_vlan", P1, OLD), ("add_to_vlan", P1, NEW)]
        await stage.finish()


async def test_the_number_can_be_the_same_one(stage):
    """The reservation is assigned the number it had: the port stays in it, and the owed row
    is settled with no removal driven."""
    stage.a = reservation_preferring(OLD)
    await stage.before(CUT)
    with stage.switches():
        await stage.drive("tick")
        assert [row[:3] for row in await stage.rows()] in (
            [(*REMOVAL, OLD), (*MEMBER, OLD)],
            [(*MEMBER, OLD), (*REMOVAL, OLD)],
        )
        await stage.finish()
    assert ("remove_from_vlan", P1, OLD) not in [call[1:] for call in stage.driven]


async def test_a_port_that_owes_a_removal_there_joins_once_it_is_out(stage):
    """The port has a row on the allocation it is assigned now, which owes a removal: a tick
    drives the removal and leaves the join as it is, and the next one joins the port."""
    await stage.before(CUT)
    await stage.beside("RELEASED", attempts=1, last_error="boom")
    stage.members.add((stage.s1, P1, NEW))
    with stage.switches():
        driven, _ = await stage.drive("tick")
        assert [call for call in driven if call[1] == P1] == [("remove_from_vlan", P1, NEW)]
        assert await stage.rows() == [(*JOIN, OLD, ATTEMPTS, REASON)]
        await stage.drive("tick")
        assert await stage.rows() == [OWED, (*MEMBER, NEW, ATTEMPTS, None)]
        await stage.finish()


async def test_a_pending_join_the_port_has_there_already_stands_for_it(stage):
    """Two pending joins of one port: the one that is reached is driven, once, and the other
    owes its removal."""
    await stage.before(CUT)
    _va, there = await stage.beside("ACTIVE", attempts=1, last_error="other")
    with stage.switches():
        driven, _ = await stage.drive("tick")
        assert driven.count(("add_to_vlan", P1, NEW)) == 1
        assert await stage.rows() == [OWED, (*MEMBER, NEW, 1, None)]
        assert (await stage.row(there))[0] == "ACTIVE"
        await stage.finish()


@pytest.mark.parametrize("channel", CHANNELS)
async def test_a_join_that_is_assigned_no_number_leaves_the_old_one_too(stage, channel):
    """The component assigns none: nothing is driven, the refusal is on a row that names no
    allocation, and the row read owes its removal."""
    await stage.before(CUT)
    with stage.switches():
        with no_number(stage):
            driven, _ = await stage.drive(channel)
            assert driven == []
            refused = (*JOIN, None, 1, vlan_service.NoFreeVlanNumber.row_reason)
            assert await stage.rows() == [refused, OWED]
        await stage.finish()
    assert await stage.numbers_of() == {NEW}


# --- the attempts ---


async def test_the_attempts_go_on_counting_and_the_tick_stops_at_the_cap(stage):
    """The switch refuses every join: the attempts of the row read are carried to the new one,
    the tick stops at the cap, and a manual retry drives the port still."""
    cap = settings.wiring_retry_max_attempts
    await stage.before(CUT, attempts=cap - 1)
    stage.refuse = {(stage.s1, "add_to_vlan")}
    with stage.switches():
        await stage.drive("tick")
        first = [call[1:] for call in stage.driven if call[1] == "add_to_vlan"]
        assert first and set(first) == {("add_to_vlan", P1, NEW)}
        for _ in range(3):
            driven, _ = await stage.drive("tick")
            assert "add_to_vlan" not in {call[0] for call in driven}
        (row,) = await stage.rows()
        assert row[:3] == (*JOIN, NEW) and row[3] >= cap
        stage.refuse = set()
        await stage.drive("manual")
        assert [row[:3] for row in await stage.rows()] == [(*MEMBER, NEW)]


async def test_a_retry_that_ends_after_the_move_leaves_a_join_the_tick_takes_up(stage):
    """At the attempts cap, under the reason of a join that was started: the tick takes such a
    row up (WIRE-RETRY-13), also on the allocation it was moved to."""
    cap = settings.wiring_retry_max_attempts
    await stage.before(CUT, attempts=cap, last_error=JOIN_STARTED, claimed_until=LONG_AGO)

    async def _ends():
        raise ProcessEnded

    with stage.switches():
        with after_the_move(_ends), pytest.raises(ProcessEnded):
            await stage.drive("tick")
        assert await stage.rows() == [OWED, (*JOIN, NEW, cap, JOIN_STARTED)]
        await stage.finish()
    assert await stage.numbers_of() == {NEW}


# --- cabling does not answer ---


@pytest.mark.parametrize("state", ["reached_by_the_stored_fabric", CUT])
@pytest.mark.parametrize("lost", LOST_ANSWERS)
async def test_without_an_answer_a_tick_drives_and_writes_nothing(stage, lost, state, caplog):
    """The reservation's rows are left as they are, the tick counts them, and one line names the
    exception's class and nothing of the answer. Another reservation's rows are driven."""
    row_id = await stage.before(state)
    before = await stage.facts(row_id)
    other = await _another_reservation_s_removal(stage)
    stage.cabling = LOST_ANSWERS[lost]
    with stage.switches():
        driven, stats = await stage.drive("tick")
        assert [call for call in driven if call[1]] == [("remove_from_vlan", P3, OLD + 2)]
        assert (await stage.row(other))[0] == "RELEASED"
        assert await stage.facts(row_id) == before
        assert (stats["skipped_upstream"], stats["still_failed"]) == (1, 1)
        (line,) = [
            r
            for r in caplog.records
            if getattr(r, "action", "") == wiring_retry_service.RESERVATION_UPSTREAM_FAILED_ACTION
        ]
        assert line.error_class == "TransientUpstreamError"
        assert "10.0.0.9" not in line.getMessage()
        await stage.finish()
    assert await stage.numbers_of() == {OLD if state != CUT else NEW}


async def _another_reservation_s_removal(stage) -> uuid.UUID:
    b = uuid.uuid4()
    async with Sessions() as s:
        va = VlanAssignment(
            reservation_id=b,
            fabric_id=uuid.uuid4(),
            vlan_id=OLD + 2,
            switch_device_ids=[stage.s2],
            status="ACTIVE",
        )
        s.add(va)
        await s.commit()
    return await stage.seed_row(
        P3,
        switch=stage.s2,
        status="FAILED",
        intended="RELEASED",
        reservation_id=b,
        vlan_assignment_id=va.id,
    )


async def test_a_lookup_with_no_answer_leaves_the_next_reservation_s_join_asked(stage):
    """Two reservations have a pending join on one switch, each on an allocation that does not
    reach it. The first one's lookup has no answer and its row is left as it is; the second one
    asks again, is answered, and its join moves."""
    row_id = await stage.before(CUT, created_at=LONG_AGO)
    before = await stage.facts(row_id)
    b, port = reservation_preferring(NEW), "0/0/6"
    async with Sessions() as s:
        va = VlanAssignment(
            reservation_id=uuid.UUID(b),
            fabric_id=uuid.uuid4(),
            vlan_id=OLD + 20,
            switch_device_ids=[stage.s2],
            status="ACTIVE",
        )
        s.add(va)
        await s.commit()
    second = await stage.seed_row(
        port, status="FAILED", reservation_id=uuid.UUID(b), vlan_assignment_id=va.id
    )
    stage.wanted = (*stage.wanted, port)
    answers = stage.fabric_id

    async def _the_first_is_lost(switch_id):
        stage.cabling = LOST_ANSWERS["no_answer"] if not stage.asked else None
        return await answers(switch_id)

    stage.fabric_id = _the_first_is_lost
    with stage.switches():
        await stage.retry()
    joins = [call[1:] for call in stage.driven if call[1] == "add_to_vlan"]
    assert joins == [("add_to_vlan", port, NEW)]
    assert await stage.facts(row_id) == before
    assert (await stage.row(second))[0] == "ACTIVE"


async def test_an_anchor_with_no_answer_is_no_answer(stage):
    """S1 is answered for and S2, which the allocation lists, is not."""
    row_id = await stage.before(CUT)
    before = await stage.facts(row_id)
    answers = stage.fabric_id

    async def _s2_is_lost(switch_id):
        stage.cabling = LOST_ANSWERS["a_500"] if str(switch_id) == stage.s2 else None
        return await answers(switch_id)

    stage.fabric_id = _s2_is_lost
    with stage.switches():
        driven, stats = await stage.drive("tick")
    assert driven == [] and stats["skipped_upstream"] == 1
    assert await stage.facts(row_id) == before


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("state", ["reached_by_the_stored_fabric", CUT, "none"])
async def test_a_removal_is_driven_while_a_join_has_no_answer(stage, state, channel):
    """One reservation has a pending join, a removal owed on the join's switch, and one owed on
    an allocation nothing else names. Both removals are driven and that allocation is released;
    the join's row is left as it is, and the manual retry says that a read failed."""
    row_id = await stage.before(state)
    before = await stage.facts(row_id)
    alone = await stage.allocation(OLD + 5, apart=True)
    owed = [await stage.owes(P3), await stage.owes("0/0/9", alone)]
    stage.cabling = LOST_ANSWERS["no_answer"]
    with stage.switches():
        if channel == "tick":
            _driven, stats = await stage.drive("tick")
            assert (stats["released"], stats["skipped_upstream"]) == (2, 1)
        else:
            with pytest.raises(TransientUpstreamError):
                await stage.by_hand()
        assert [(await stage.row(r))[0] for r in owed] == ["RELEASED", "RELEASED"]
        assert await stage.facts(row_id) == before
        assert "add_to_vlan" not in {call[1] for call in stage.driven}
        async with Sessions() as s:
            assert (await s.get(VlanAssignment, alone)).status == "RELEASED"
        await stage.finish()


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("state", [CUT, "none"])
async def test_the_port_s_own_removal_is_driven_while_its_join_has_no_answer(stage, state, channel):
    """The port of the join owes a removal on the allocation it is assigned. It is out of that
    number after the first pass, the join waits for as long as cabling does not answer, and then
    the port is joined, on one row."""
    row_id = await stage.before(state)
    before = await stage.facts(row_id)
    await stage.beside("RELEASED", attempts=1, last_error="boom")
    stage.members.add((stage.s1, P1, NEW))
    stage.cabling = LOST_ANSWERS["no_answer"]
    with stage.switches():
        for _ in range(3):
            if channel == "tick":
                await stage.retry()
            else:
                with pytest.raises(TransientUpstreamError):
                    await stage.by_hand()
            assert await stage.numbers_of() == set() and await stage.facts(row_id) == before
        port_calls = [call[1:] for call in stage.driven if call[2]]
        assert port_calls == [("remove_from_vlan", P1, NEW)]
        await stage.finish()
    assert await stage.numbers_of() == {NEW}


async def test_what_the_removals_raise_is_answered_before_the_lookup_with_no_answer(stage):
    """By hand: the join has no answer, and the apply of the removal raises something else."""
    row_id = await stage.before(CUT)
    before = await stage.facts(row_id)
    await stage.owes(P3)
    stage.cabling = LOST_ANSWERS["no_answer"]

    async def _raises(*_args, **_kwargs):
        raise LiveRowWriteRefused("every round lost")

    with patch.object(nats_consumer, "_apply_l2_memberships", new=_raises), stage.switches():
        with pytest.raises(LiveRowWriteRefused):
            await stage.by_hand()
    assert await stage.facts(row_id) == before


async def _through_the_route(stage, monkeypatch):
    from app.main import app
    from app.routers import executions as ex_router
    from httpx import ASGITransport, AsyncClient

    monkeypatch.setattr(ex_router, "make_session_ctx_factory", stage.factory)
    monkeypatch.setattr(
        ex_router,
        "reattempt_reservation",
        functools.partial(wiring_retry_service.reattempt_reservation, reader=stage._reader()),
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(
            f"/internal/reservations/{stage.a}/wiring/retry",
            headers={"X-Internal-Token": "test-token"},
        )


async def test_the_manual_retry_route_joins_the_port_where_it_is_reached(stage, monkeypatch):
    """The answer has the row the retry read, on the number it is in now, and the next one the
    row of the removal it left owed."""
    row_id = await stage.before(CUT)
    with stage.switches():
        resp = await _through_the_route(stage, monkeypatch)
        assert resp.status_code == 200
        (told,) = resp.json()["results"]
        assert (told["id"], told["outcome"], told["vlan"]) == (str(row_id), "reconnected", NEW)
        assert await stage.rows() == [OWED, (*MEMBER, NEW, ATTEMPTS, None)]
        resp = await _through_the_route(stage, monkeypatch)
        (told,) = resp.json()["results"]
        assert (told["outcome"], told["vlan"]) == ("released", OLD)
        await stage.finish()


@pytest.mark.parametrize("lost", ["no_answer", "a_500", "no_uuid"])
async def test_the_manual_retry_route_answers_503_with_nothing_driven(stage, monkeypatch, lost):
    row_id = await stage.before("reached_by_the_stored_fabric")
    before = await stage.facts(row_id)
    stage.cabling = LOST_ANSWERS[lost]
    with stage.switches():
        resp = await _through_the_route(stage, monkeypatch)
        assert resp.status_code == 503
        assert stage.driven == [] and await stage.facts(row_id) == before
        await stage.finish()


# --- another pass beside the retry ---


@pytest.mark.parametrize("stop", STOPS)
@pytest.mark.parametrize("other", OTHERS)
async def test_another_pass_beside_a_moving_join(stage, other, stop):
    await another_pass_beside_a_moving_join(stage, other, stop)


@pytest.mark.parametrize("join", MOVED_JOINS)
async def test_a_save_that_read_the_rows_before_the_move_drops_the_port(stage, join):
    await a_save_that_read_the_rows_before_the_move(stage, join)


async def test_a_cable_put_back_after_the_question_keeps_the_join_where_it_is(stage):
    """The number is assigned with lookups of its own, so the allocation the row names is
    found to reach the switch again, and the join is started on it."""
    row_id = await stage.before(CUT)

    async def _back():
        stage.cable()

    with stage.switches():
        with after_the_question(_back):
            await stage.drive("tick")
        assert await stage.rows() == [(*MEMBER, OLD, ATTEMPTS, None)]
        assert (await stage.row(row_id))[0] == "ACTIVE"


async def test_a_cable_removed_after_the_question_is_not_looked_at_again(stage):
    """The limit of WIRE-VLAN-2: a join on its way, like a port that is joined, stays on its
    allocation."""
    await stage.before("reached_by_the_stored_fabric")
    with stage.switches():
        join = stage.on(RETRY, "add_to_vlan", P1)
        tick = asyncio.create_task(stage.retry())
        await join.until_sent()
        stage.cut()
        join.let_it_go()
        await tick
        assert await stage.rows() == [(*MEMBER, OLD, ATTEMPTS, None)]


# --- the move ---


async def _the_reservation_ended(stage, _row_id, _va):
    await stage.freeze()


async def _the_allocation_was_released(stage, _row_id, va):
    await stage.alter(va, status="RELEASED")


async def _write(row_id, **values):
    async with Sessions() as s:
        await s.execute(
            update(L2PortAssignment).where(L2PortAssignment.id == row_id).values(**values)
        )
        await s.commit()


async def _the_row_was_written(_stage, row_id, _va):
    await _write(row_id, last_error=REASON)


async def _the_row_is_claimed(_stage, row_id, _va):
    await _write(row_id, claimed_until=datetime.now(timezone.utc) + timedelta(minutes=5))


async def _the_port_is_joined(stage, _row_id, va):
    await stage.seed_row(P1, vlan_assignment_id=va)


async def _the_port_is_joined_elsewhere(stage, _row_id, _va):
    await stage.seed_row(P1, vlan_assignment_id=await stage.allocation(NEW + 1, apart=True))


async def _the_port_owes_a_removal_there(stage, _row_id, va):
    await stage.seed_row(P1, status="FAILED", intended="RELEASED", vlan_assignment_id=va)


@pytest.mark.parametrize(
    "meanwhile",
    [
        _the_reservation_ended,
        _the_allocation_was_released,
        _the_row_was_written,
        _the_row_is_claimed,
        _the_port_is_joined,
        _the_port_is_joined_elsewhere,
        _the_port_owes_a_removal_there,
    ],
    ids=lambda f: f.__name__.strip("_"),
)
async def test_a_join_is_not_moved_over_what_was_written_since(stage, meanwhile):
    row_id = await stage.before(CUT)
    va = await stage.allocation(NEW, apart=True)
    async with Sessions() as s:
        read = await s.get(L2PortAssignment, row_id)
    await meanwhile(stage, row_id, va)
    before, claims = await stage.rows(), WiringRowClaims()
    assert await move_pending_join(stage.factory(), read, va, claims=claims) is False
    assert await stage.rows() == before
    assert claims.lost == ({row_id} if meanwhile is _the_row_is_claimed else set())


# --- what the question costs ---


async def test_a_tick_asks_cabling_once_for_all_the_joins_on_a_switch(stage):
    """Of two reservations here."""
    await stage.before("reached_by_the_stored_fabric")
    b = uuid.uuid4()
    async with Sessions() as s:
        va = VlanAssignment(
            reservation_id=b, fabric_id=stage.fabric, vlan_id=OLD + 2, switch_device_ids=[stage.s2]
        )
        s.add(va)
        await s.commit()
    await stage.seed_row(P1, status="FAILED", reservation_id=b, vlan_assignment_id=va.id)
    ports = [f"1/0/{n}" for n in range(1, 13)]
    for port in ports:
        await stage.seed_row(port, status="FAILED", last_error=REASON)
    stage.wanted = (*stage.wanted, *ports)
    with stage.switches():
        await stage.retry()
    assert len([call for call in stage.driven if call[1] == "add_to_vlan"]) == len(ports) + 2
    assert stage.asked == [stage.s1]


async def test_a_removal_asks_cabling_nothing(stage):
    await stage.seed_n1()
    await stage.owes(P2)
    stage.wanted = ()
    with stage.switches():
        driven, _ = await stage.drive("tick")
    assert ("remove_from_vlan", P2, OLD) in driven and stage.asked == []
