"""One pass at a time drives a port's membership of a VLAN number (WIRE-L2-10): a fork save
and a retry of one reservation meet on one port, through the consumer's handler and the real
retry channels, with every step of either held where the test wants it (`_one_pass_stage`).

The invariant after each: a port the fork asks for and the switch does not have is waited for
by a row in the join direction or by a version that is not stamped, every ACTIVE row's port is
in its number, and no port was driven into a number and out of it at once. Then everything
answers, and what the fork asks for is so.
"""

import asyncio
import uuid
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from app.config import settings
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.services import nats_consumer, wiring_step
from app.services.l2_membership_service import (
    JOIN_UNDO_PENDING_REMOVAL,
    LANDED_JOIN_PENDING_REMOVAL,
    _park_moved_join,
    park_stale_l2_build_unless_number_held,
    record_l2_failed,
    record_l2_membership_active,
    release_l2_membership,
    settle_undone_join,
)
from app.services.l2_port_drive import another_pass_drives
from app.services.wiring_claim import ParkHolds, WiringRowClaims, claim_budget
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._held_allocation_stage import P1, P2, P3
from tests._one_pass_stage import (
    ANSWERS,
    APPLIED,
    DEFERRED,
    HELD,
    ORDERS,
    OWED_ON,
    RETRY,
    SAVE,
    SAVE_STOPS,
    TwoPassStage,
    a_save_beside_a_removal,
    owed_removal,
    undefined,
)
from tests._started_join_stage import NIL, ProcessEnded

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
Sessions = async_sessionmaker(test_engine, expire_on_commit=False)

JOIN, REMOVAL = ("FAILED", "ACTIVE"), ("FAILED", "RELEASED")


def _in(seconds: float) -> datetime:
    return datetime.now(timezone.utc) + timedelta(seconds=seconds)


@pytest.fixture
async def stage():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    staged = TwoPassStage(Sessions)
    await staged.seed()
    yield staged
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


# --- a save that asks for a port a retry is removing ---


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("stops_at", SAVE_STOPS)
@pytest.mark.parametrize("owed_on", OWED_ON)
async def test_a_save_beside_a_removal_keeps_the_port_wanted(stage, owed_on, stops_at, order):
    answer = await a_save_beside_a_removal(stage, owed_on, stops_at, order)
    assert await stage.left_out() == []
    if order != "recorded_inside_the_save":
        # The save joins on the allocation of the owed row in the first two cases. There it
        # can write nothing; beside a row of another allocation a failure gets its own row.
        on_its_row = owed_on in ("the_one_allocation", "the_older_one")
        same_number = owed_on != "another_number"
        held = {"at_nothing": same_number, "at_the_number": False}.get(stops_at, on_its_row)
        assert answer == (HELD if held else APPLIED)
        rows = await stage.port_rows(P1)
        joined = ("ACTIVE", "ACTIVE") if stops_at == "at_nothing" else JOIN
        assert [row[:2] for row in rows] == ([] if held else [joined])
    with stage.switches():
        await stage.settle()


async def test_the_other_ports_of_the_switch_get_their_failure(stage):
    """The login fails for the whole switch while a retry removes P1: P3 is recorded, P1 is
    left to the retry, and the save is applied again, which joins both."""
    owed = await stage.owes(P1)
    with stage.switches():
        removal = stage.on(RETRY, "remove_from_vlan", P1)
        tick = asyncio.create_task(stage.retry())
        await removal.until_sent()
        held = await stage.facts(owed)
        with SAVE_STOPS["at_the_login"](stage):
            assert await stage.commit(P1, P2, P3) == HELD
        assert await stage.facts(owed) == held
        assert await stage.port_rows(P3) == [(*JOIN, stage.vlan, False)]
        removal.let_it_go()
        await tick
        assert await stage.event() == APPLIED
        assert await stage.left_out() == []
        await stage.settle()


# --- a retry that would remove a port another pass is joining ---


@pytest.mark.parametrize("answers", sorted(ANSWERS) + ["it_joins"])
@pytest.mark.parametrize("number", ["the_same", "another"])
@pytest.mark.parametrize("older", [True, False])
async def test_a_removal_waits_for_a_join_in_its_number(stage, older, number, answers):
    """P1 owes a removal on an allocation that reaches no switch of the fork any more, so the
    save joins it on N1. A tick, and a manual retry, meet the join while it is out."""
    vlan = stage.vlan + (number == "another")
    va = await stage.beside_n1(vlan, older=older)
    owed = await stage.owes(P1, va)
    before = await stage.facts(owed)
    if answers != "it_joins":
        stage.answers = {(SAVE, "add_to_vlan"): answers}
    real = nats_consumer.l2_join_numbers.resolve_add_allocations

    async def _on_n1(*args, **kwargs):
        numbers = await real(*args, **kwargs)
        numbers.allocations.update(dict.fromkeys(numbers.allocations, (stage.n1, stage.vlan)))
        return numbers

    with (
        stage.switches(),
        patch.object(nats_consumer.l2_join_numbers, "resolve_add_allocations", new=_on_n1),
    ):
        join = stage.on(SAVE, "add_to_vlan", P1)
        save = asyncio.create_task(stage.commit(P1, P2))
        await join.until_sent()
        tick = await stage.retry()
        by_hand = await stage.by_hand()
        removed = [call for call in stage.driven if call[1] == "remove_from_vlan"]
        if number == "the_same":
            assert removed == [] and await stage.facts(owed) == before
            assert tick["in_progress"] == 1, tick
            assert [r["outcome"] for r in by_hand["results"]] == ["in_progress"] * 2
        else:
            assert removed == [(RETRY, "remove_from_vlan", P1, vlan)]
            assert (await stage.facts(owed))[0] == "RELEASED"
        join.let_it_go()
        assert await save == APPLIED
        assert await stage.left_out() == []
        await stage.settle()


@pytest.mark.parametrize("lands", ["before_the_rows_are_read", "after_the_first_answer"])
async def test_a_join_that_lands_between_two_questions_keeps_its_port(stage, lands):
    """A retry's removal asks who joins the port and whether the port holds the number. A join
    that lands goes from the one answer to the other, so the started join is asked for first:
    one that lands after that answer was seen by it, and one before it holds the number."""
    owed = await stage.owes(P1, await stage.beside_n1(stage.vlan, older=False))
    questions = ("another_pass_drives", "settle_removal_if_number_held")
    with stage.switches(), ExitStack() as stack:
        join = stage.on(SAVE, "add_to_vlan", P1)
        save = asyncio.create_task(stage.commit(P1, P2))

        def _landing(name, *, before):
            real = getattr(wiring_step, name)

            async def _call(*args, **kwargs):
                answer = None if before else await real(*args, **kwargs)
                join.let_it_go()
                assert await save == APPLIED
                return await real(*args, **kwargs) if before else answer

            return patch.object(wiring_step, name, new=_call)

        if lands == "before_the_rows_are_read":
            stack.enter_context(_landing("live_rows_of_port", before=True))
        else:
            for name in questions:
                stack.enter_context(_landing(name, before=False))
        await join.until_sent()
        await stage.retry()
        assert [call for call in stage.driven if call[1] == "remove_from_vlan"] == []
        assert await stage.left_out() == []
        settled = (await stage.facts(owed))[0] == "RELEASED"
        assert settled == (lands == "before_the_rows_are_read")
        await stage.settle()


@pytest.mark.parametrize("acts", ["the_join_first", "the_save_first"])
async def test_a_save_that_drops_a_port_waits_for_its_join_in_the_same_number(stage, acts):
    """P1 has a pending join on each of two allocations of one number. A manual retry that read
    the older fork is joining it on one when a save drops the port: the save removes nothing
    from the number on the other row either, and once applied again leaves nothing."""
    va = await stage.beside_n1(stage.vlan, older=True)
    rows = [
        await stage.seed_row(P1, status="FAILED", vlan_assignment_id=a, last_error="boom")
        for a in (va, stage.n1)
    ]
    stage.wanted = (P1, P2)
    with stage.switches():
        join = stage.on(RETRY, "add_to_vlan", P1)
        by_hand = asyncio.create_task(stage.by_hand())
        await join.until_sent()
        before = [await stage.facts(row) for row in rows]
        if acts == "the_join_first":
            await join.let_it_act()
        assert await stage.commit(P2) == HELD
        assert [c for c in stage.driven if c[1] == "remove_from_vlan"] == []
        assert [await stage.facts(row) for row in rows] == before
        join.let_it_go()
        await by_hand
        assert await stage.event() == APPLIED
        assert await stage.left_out() == []
        await stage.settle()


async def test_no_join_starts_while_a_save_removes_an_active_port(stage):
    """The one drive under no claim: P2's row stays ACTIVE while the save removes the port, and
    a retry that read the older fork starts no join of it on its other allocation."""
    va = await stage.beside_n1(stage.vlan, older=True)
    await stage.seed_row(P2, status="FAILED", vlan_assignment_id=va, last_error="boom")
    with stage.switches():
        removal = stage.on(SAVE, "remove_from_vlan", P2)
        save = asyncio.create_task(stage.commit())
        await removal.until_sent()
        stage.wanted = (P2,)
        await stage.retry()
        stage.wanted = ()
        assert [c for c in stage.driven if c[1] == "add_to_vlan"] == []
        removal.let_it_go()
        await save
        assert await stage.left_out() == []
        await stage.settle()


@pytest.mark.parametrize("answers", ["it_joins", "refused", "acted_then_refused"])
@pytest.mark.parametrize("joins", ["before_the_removal", "after_the_removal"])
async def test_the_end_of_the_reservation_takes_the_port_out_beside_a_join(stage, joins, answers):
    """The teardown asks nobody: it removes the port from the number on the owed row while a
    save's join of it, started before the end, is still out. In both orders of the switch's two
    acts the port is out of its VLAN when all is recorded, and nothing is left."""
    va = await stage.beside_n1(stage.vlan, older=False)
    await stage.owes(P1, va, last_error=LANDED_JOIN_PENDING_REMOVAL)
    if answers != "it_joins":
        stage.answers = {(SAVE, "add_to_vlan"): answers}
    with stage.switches():
        join = stage.on(SAVE, "add_to_vlan", P1)
        save = asyncio.create_task(stage.commit(P1, P2))
        await join.until_sent()
        await stage.freeze()
        if joins == "before_the_removal":
            await join.let_it_act()
        stage.wanted = ()
        await nats_consumer._teardown_from_ledgers(stage.a, stage._reader(), stage.factory())
        assert (RETRY, "remove_from_vlan", P1, stage.vlan) not in stage.driven
        join.let_it_go()
        assert await save == APPLIED  # the end is no other pass's drive to wait for
        await stage.end_claims()
        for _ in range(2):
            await stage.retry()
    assert stage.members == set()
    assert await stage.port_rows(P1) == await stage.port_rows(P2) == []


# --- each request of either pass lost, or answered late or in a wrong shape ---


@pytest.mark.parametrize("owed_on", OWED_ON)
@pytest.mark.parametrize("answer", ANSWERS)
@pytest.mark.parametrize(
    ("who", "action"),
    [
        (RETRY, "login"),
        (RETRY, "remove_from_vlan"),
        (RETRY, "logout"),
        (SAVE, "login"),
        (SAVE, "create_vlan"),
        (SAVE, "add_to_vlan"),
        (SAVE, "logout"),
    ],
)
async def test_an_answer_that_is_lost_or_wrong_loses_no_port(stage, who, action, answer, owed_on):
    await owed_removal(stage, owed_on)
    await undefined(stage)
    stage.answers = {(who, action): answer}
    with stage.switches():
        if (who, action) == (RETRY, "login"):
            await stage.retry()  # the call may not be made at all
            await stage.commit(P1, P2)
        else:
            removal = stage.on(RETRY, "remove_from_vlan", P1)
            tick = asyncio.create_task(stage.retry())
            await removal.until_sent()
            await stage.commit(P1, P2)
            removal.let_it_go()
            await tick
        assert await stage.left_out() == []
        # Applied again, or retried, with the same answer still wrong.
        await stage.event()
        await stage.retry()
        assert await stage.left_out() == []
        await stage.settle()


@pytest.mark.parametrize("who", [SAVE, RETRY])
async def test_a_read_with_no_answer_loses_no_port(stage, who):
    await stage.owes(P1)
    with stage.switches():
        if who == SAVE:
            removal = stage.on(RETRY, "remove_from_vlan", P1)
            tick = asyncio.create_task(stage.retry())
            await removal.until_sent()
            stage.unread = SAVE
            assert await stage.commit(P1, P2) == DEFERRED
            removal.let_it_go()
            await tick
        else:
            stage.unread = RETRY
            await stage.retry()
            assert await stage.commit(P1, P2) == APPLIED
        assert await stage.left_out() == []
        await stage.settle()


# --- how long a save is held ---


@pytest.mark.parametrize("owed_on", ["the_one_allocation", "the_younger_one"])
async def test_a_save_is_held_no_longer_than_the_claim_of_a_pass_that_died(stage, owed_on):
    """The retry's process ends inside the removal. Each delivery and sweep of the save is held
    until the claim's end, 300 seconds at the defaults, and the first one after it joins."""
    assert settings.execution_timeout_seconds == 30 and not settings.allow_driver_pip_install
    assert claim_budget() == timedelta(seconds=300)
    owed = await owed_removal(stage, owed_on)
    real = stage._execute

    def _dies(driver_path, action, context, **kwargs):
        answer = real(driver_path, action, context, **kwargs)
        if action == "remove_from_vlan":
            raise ProcessEnded
        return answer

    stage._execute = _dies
    with stage.switches():
        began = datetime.now(timezone.utc)
        with pytest.raises(ProcessEnded):
            await stage.retry()
        stamp = (await stage.facts(owed))[-1].replace(tzinfo=timezone.utc)
        assert timedelta(0) <= stamp - claim_budget() - began < timedelta(seconds=30)

        class _Clock(datetime):
            at = stamp

            @classmethod
            def now(cls, tz=None):
                return cls.at

        with (
            patch("app.services.wiring_claim.datetime", _Clock),
            patch("app.services.l2_port_drive.datetime", _Clock),
        ):
            _Clock.at = stamp - timedelta(seconds=1)
            assert await stage.commit(P1, P2) == HELD
            assert await stage.event() == HELD
            _Clock.at = stamp
            assert await stage.event() == APPLIED
        assert ("ACTIVE", "ACTIVE", stage.vlan, False) in await stage.port_rows(P1)
        assert await stage.left_out() == []


@pytest.mark.parametrize("owed_on", ["the_one_allocation", "the_younger_one"])
async def test_a_removal_that_always_fails_does_not_hold_the_save(stage, owed_on):
    """The switch refuses the removal at every retry. The save is held only while a retry is
    inside the call; applied again after it, it joins the port, and the owed removal of that
    number is settled with no further call."""
    await owed_removal(stage, owed_on)
    stage.answers = {(RETRY, "remove_from_vlan"): "refused"}
    with stage.switches():
        removal = stage.on(RETRY, "remove_from_vlan", P1)
        tick = asyncio.create_task(stage.retry())
        await removal.until_sent()
        assert await stage.commit(P1, P2) == HELD
        assert (await stage.port_rows(P1))[0][:2] == REMOVAL
        removal.let_it_go()
        await tick
        assert await stage.event() == APPLIED
        calls = len(stage.driven)
        await stage.retry()
        assert await stage.port_rows(P1) == [("ACTIVE", "ACTIVE", stage.vlan, False)]
        assert stage.driven[calls:] == []
        assert await stage.left_out() == []


# --- the question itself ---


async def _rows(port=P1) -> list[L2PortAssignment]:
    async with Sessions() as s:
        rows = await s.scalars(
            select(L2PortAssignment)
            .where(L2PortAssignment.port == port)
            .order_by(L2PortAssignment.created_at)
        )
        return list(rows)


@pytest.mark.parametrize("claim", ["live", "ended", "none"])
@pytest.mark.parametrize("row_on", ["n1", "same_number", "same_number_released", "other", "nil"])
@pytest.mark.parametrize("state", [JOIN, REMOVAL, ("ACTIVE", "ACTIVE")])
@pytest.mark.parametrize("toward", ["ACTIVE", "RELEASED"])
async def test_what_is_in_the_way(stage, toward, state, row_on, claim):
    """Asked for N1. A drive the other way of the same number, on any allocation, whatever
    became of it; a join of any number is in the way of a join; nothing else."""
    named = {
        "n1": stage.n1,
        "same_number": await stage.allocation(stage.vlan, apart=True),
        "same_number_released": await stage.allocation(stage.vlan, "RELEASED", apart=True),
        "other": await stage.allocation(stage.vlan + 1),
        "nil": NIL,
    }[row_on]
    until = {"live": _in(60), "ended": _in(-1), "none": None}[claim]
    await stage.seed_row(
        P1, status=state[0], intended=state[1], vlan_assignment_id=named, claimed_until=until
    )
    same = row_on in ("n1", "same_number", "same_number_released")
    driven = claim == "live" and state[0] == "FAILED"
    opposite = state[1] != toward
    expected = driven and (same if opposite else toward == "ACTIVE")
    holds = ParkHolds()
    async with Sessions() as s:
        found = await another_pass_drives(
            s, await _rows(), toward=toward, allocation_id=stage.n1, holds=holds
        )
    assert (found is not None) == expected
    asked_for = state == JOIN and toward == "ACTIVE" and row_on == "n1"
    assert holds.opposed == ({(stage.s1, P1, str(named))} if expected and not asked_for else set())


async def test_a_drive_the_other_way_is_found_beside_other_rows(stage):
    """Of three rows of the port, one removal from another number and one from this number are
    both under way."""
    other = await stage.allocation(stage.vlan + 1)
    twin = await stage.allocation(stage.vlan, apart=True)
    for va in (other, twin):
        await stage.seed_row(
            P1, status="FAILED", intended="RELEASED", vlan_assignment_id=va, claimed_until=_in(60)
        )
    await stage.seed_row(P1, status="FAILED", last_error="boom")
    async with Sessions() as s:
        found = await another_pass_drives(s, await _rows(), toward="ACTIVE", allocation_id=stage.n1)
    assert found.vlan_assignment_id == twin


async def test_two_allocations_with_no_number_are_not_one_number(stage):
    """A removal owed on an allocation that no longer exists is in the way of nothing."""
    await stage.seed_row(
        P1,
        status="FAILED",
        intended="RELEASED",
        vlan_assignment_id=uuid.uuid4(),
        claimed_until=_in(60),
    )
    async with Sessions() as s:
        assert (
            await another_pass_drives(s, await _rows(), toward="ACTIVE", allocation_id=NIL) is None
        )


async def test_asking_costs_nothing_when_no_other_pass_drives_the_port(stage):
    """No statement: the callers have the port's rows, and the numbers are read only when a row
    of another allocation is being driven the other way."""
    await stage.owes(P1, await stage.allocation(stage.vlan, apart=True))
    await stage.seed_row(P1, status="FAILED", claimed_until=_in(-1))
    rows = await _rows()
    for toward in ("ACTIVE", "RELEASED"):
        assert await another_pass_drives(None, rows, toward=toward, allocation_id=stage.n1) is None
    rows[1].claimed_until = _in(60)  # on the allocation asked for: no number is compared
    assert (
        await another_pass_drives(None, rows, toward="RELEASED", allocation_id=stage.n1) is rows[1]
    )


# --- the writers by key ---


async def _write(stage, name, *, own=None, holds=None):
    async with Sessions() as s:
        key = (s, stage.a, stage.s1, P1)
        if name == "a_failed_join":
            return await record_l2_failed(
                s, stage.a, stage.n1, stage.s1, P1, 1, "x", intended="ACTIVE", holds=holds
            )
        if name == "a_failed_removal":
            return await record_l2_failed(
                s, stage.a, stage.n1, stage.s1, P1, 1, "x", intended="RELEASED", holds=holds
            )
        if name == "a_removal_that_succeeded":
            return await release_l2_membership(
                *key, expected_vlan_assignment_id=stage.n1, own_claim=own
            )
        if name == "an_undo_that_succeeded":
            return await settle_undone_join(*key, vlan_assignment_id=stage.n1, own_claim=own)
        return await record_l2_membership_active(s, stage.a, stage.n1, stage.s1, P1)


WRITERS = (
    "a_failed_join",
    "a_failed_removal",
    "a_removal_that_succeeded",
    "an_undo_that_succeeded",
    "a_landed_join",
)


@pytest.mark.parametrize("claim", ["live", "ended"])
@pytest.mark.parametrize("writer", WRITERS)
async def test_a_write_by_key_leaves_a_removal_another_pass_is_making(stage, writer, claim):
    until = _in(60) if claim == "live" else _in(-1)
    reason = JOIN_UNDO_PENDING_REMOVAL if writer == "an_undo_that_succeeded" else "boom"
    row = await stage.owes(P1, claimed_until=until, last_error=reason)
    before, holds = await stage.facts(row), ParkHolds()
    await _write(stage, writer, holds=holds)
    after = await stage.facts(row)
    if claim == "ended":
        assert after != before and after[-1] is None
        assert holds.opposed == set()
        return
    assert after == before
    # Only the join wants the port the other way: the same removal is nothing to be told of.
    told = {(stage.s1, P1, str(stage.n1))} if writer == "a_failed_join" else set()
    assert holds.opposed == told


@pytest.mark.parametrize("writer", ["a_failed_removal", "a_removal_that_succeeded"])
async def test_a_removal_leaves_a_join_another_pass_has_started(stage, writer):
    row = await stage.seed_row(P1, status="FAILED", claimed_until=_in(60))
    before, holds = await stage.facts(row), ParkHolds()
    await _write(stage, writer, holds=holds)
    assert await stage.facts(row) == before
    if writer == "a_failed_removal":
        assert holds.opposed == {(stage.s1, P1, str(stage.n1))}


@pytest.mark.parametrize(
    "writer", ["a_failed_removal", "a_removal_that_succeeded", "an_undo_that_succeeded"]
)
async def test_a_removal_is_recorded_under_the_pass_s_own_hold(stage, writer):
    own, holds = _in(60), ParkHolds()
    reason = JOIN_UNDO_PENDING_REMOVAL if writer == "an_undo_that_succeeded" else "boom"
    row = await stage.owes(P1, claimed_until=own, last_error=reason)
    holds.record(L2PortAssignment, row, own, (stage.s1, P1, str(stage.n1)))
    await _write(stage, writer, own=own, holds=holds)
    after = await stage.facts(row)
    assert after[-1] is None
    assert (
        after[:2]
        == {
            "a_failed_removal": REMOVAL,
            "a_removal_that_succeeded": ("RELEASED", "RELEASED"),
            "an_undo_that_succeeded": JOIN,
        }[writer]
    )


@pytest.mark.parametrize("writer", ["a_removal_that_succeeded", "an_undo_that_succeeded"])
async def test_a_write_under_a_claim_that_ended_leaves_a_later_claim_alone(stage, writer):
    reason = JOIN_UNDO_PENDING_REMOVAL if writer == "an_undo_that_succeeded" else "boom"
    row = await stage.owes(P1, claimed_until=_in(60), last_error=reason)
    before = await stage.facts(row)
    await _write(stage, writer, own=_in(-1))
    assert await stage.facts(row) == before


async def test_a_join_another_pass_has_started_is_not_parked(stage):
    row = await stage.seed_row(P1, status="FAILED", claimed_until=_in(60))
    async with Sessions() as s:
        assert not await _park_moved_join(s, row, stage.n1)
        await s.commit()
    assert (await stage.facts(row))[:2] == JOIN


async def test_a_stale_join_beside_an_active_row_of_its_number_is_settled_not_driven(stage):
    """The park judges the row it was asked for and not the port's first one: a removal in that
    number would take out the port that the ACTIVE row says is in it."""
    member = await stage.seed_row(P1)
    beside = await stage.beside_n1(stage.vlan, older=False)
    stale = await stage.seed_row(P1, status="FAILED", vlan_assignment_id=beside)
    before, holds = await stage.facts(member), ParkHolds()
    async with Sessions() as s:
        read = await s.get(L2PortAssignment, stale)
        assert not await park_stale_l2_build_unless_number_held(
            s, stale, "gone", read_row=read, vlan_id=stage.vlan, hold=holds
        )
    assert (await stage.facts(stale))[0] == "RELEASED"
    assert await stage.facts(member) == before and holds.opposed == set()


async def test_a_claim_given_back_is_this_pass_s_alone(stage):
    """The row is free for the next pass, and a stamp written since is left."""
    row = await stage.owes(P1)
    for taken_over in (False, True):
        claims = WiringRowClaims()
        async with Sessions() as s:
            assert await claims.claim(s, L2PortAssignment, row, intended="RELEASED")
            if taken_over:
                await s.execute(update(L2PortAssignment).values(claimed_until=_in(999)))
                await s.commit()
            await claims.give_back(s, L2PortAssignment, row)
        assert (claims.held, claims.held_direction, claims.lost) == ({}, {}, {row})
        assert ((await stage.facts(row))[-1] is not None) == taken_over


# --- a claim that ended while its call was still out (section 13) ---


async def test_a_save_whose_join_landed_on_a_row_parked_since_is_applied_again(stage):
    """The save's claim has ended while its add is out, and a retry that read the older fork
    parks the row. The join lands: the row owes the removal, so the save is not stamped."""
    with stage.switches():
        join = stage.on(SAVE, "add_to_vlan", P1)
        save = asyncio.create_task(stage.commit(P1, P2))
        await join.until_sent()
        await stage.end_claims()
        stage.wanted = (P2,)
        await stage.retry()
        stage.wanted = (P1, P2)
        assert [row[:2] for row in await stage.port_rows(P1)] == [REMOVAL]
        join.let_it_go()
        assert await save == HELD
        assert await stage.left_out() == []
        await stage.settle()
