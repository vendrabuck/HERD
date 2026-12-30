"""A fork save that is assigned no VLAN number in one cabling component stops only the
joins of that component (issue #2231, WIRE-VLAN-3).

After one pass each removal is driven, each join whose component has a number is driven,
each join whose component has none holds a row FAILED intended ACTIVE with the fixed reason
and no switch was asked for it, the Layer 3 pass ran, the version is stamped, and nothing is
dead-lettered. The retry then treats the row as its own refused joins (WIRE-RETRY-8). Before,
the refusal ended the event ahead of every one of those steps.

The stage lives in _refused_save_stage.py, which the live-PostgreSQL suite uses too.
"""

import itertools
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from app.config import settings
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import (
    l2_join_numbers,
    l2_membership_service,
    nats_consumer,
    vlan_service,
)
from app.services.l2_join_numbers import (
    SAVE_ALLOCATION_REFUSED_ACTION,
    is_as_read,
    record_refused_join,
)
from app.services.l2_membership_service import (
    JOIN_LOST_ALLOCATION_RELEASED,
    JOIN_MOVED_PENDING_REMOVAL,
    JOIN_STARTED,
    JOIN_UNDO_PENDING_REMOVAL,
)
from app.services.nats_consumer import WIRING_UNRESOLVABLE_REASON
from app.services.vlan_service import VlanAllocationContended
from app.services.wiring.upstream import TransientUpstreamError
from app.services.wiring_claim import WiringRowClaims
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._held_allocation_stage import P1, P2, P3
from tests._refused_join_stage import NIL, P4, after_each_pick
from tests._refused_save_stage import REASON, RefusedSaveStage

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)

REFUSED = ("FAILED", "ACTIVE", REASON, 1, None, NIL)
OLD_NUMBER = 5


@pytest.fixture
async def stage(monkeypatch):
    # Ten numbers fill a component as 4,093 do; the live suite uses the real range.
    monkeypatch.setattr(vlan_service, "VLAN_MAX", vlan_service.VLAN_MIN + 9)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield RefusedSaveStage(TestSessionLocal)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def numbers_kept(stage) -> set[uuid.UUID]:
    """A's ACTIVE allocations."""
    async with stage.sessions() as s:
        return set(
            await s.scalars(
                select(VlanAssignment.id).where(
                    VlanAssignment.reservation_id == uuid.UUID(stage.a),
                    VlanAssignment.status == "ACTIVE",
                )
            )
        )


# --- the invariant, over what one save can hold ---

WORK = ("join", "removal", "both")
KINDS = tuple(itertools.product((True, False), WORK))
CASES = [
    case for count in (1, 2, 3) for case in itertools.combinations_with_replacement(KINDS, count)
]


def case_id(case) -> str:
    return "+".join(f"{'full' if full else 'open'}_{work}" for full, work in case)


@pytest.mark.parametrize("case", CASES, ids=case_id)
async def test_every_part_of_a_save_but_the_refused_joins_is_applied(stage, case):
    """One to three components, each full or not, with joins, a removal, or both in each;
    the first has two switches and a join on each."""
    joins, removals, refused = set(), {}, set()
    for (full, work), switches in zip(case, stage.components, strict=False):
        if work != "join":
            va = await stage.allocation(stage.a, OLD_NUMBER, switches[0])
            await stage.member(switches[0], P1, va)
            removals[(switches[0], P1)] = va
        if work != "removal":
            joins |= {(switch, P2) for switch in switches}
        if full:
            await stage.fill(switches[0])
            # A member of the component is a number the reservation has there already.
            if work == "join":
                refused |= {(switch, P2) for switch in switches}

    assert await stage.event(*joins, routed=True) == "ack"

    assert stage.dead_letters == [] and await stage.stamped() == stage.version
    assert await stage.routed() == {stage.l3} and stage.l3_calls
    removed = [(s, p, n) for action, s, p, n in stage.membership_calls if "remove" in action]
    added = [(s, p) for action, s, p, _n in stage.membership_calls if "add" in action]
    assert sorted(removed) == sorted((s, p, OLD_NUMBER) for s, p in removals)
    assert sorted(added) == sorted(joins - refused)
    for switch, _port in removals:
        order = [action for action, s, *_ in stage.membership_calls if s == switch]
        assert order == sorted(order, reverse=True), "a port joined before the removals"
    rows = await stage.live_rows()
    assert set(rows) == joins
    for key in refused:
        assert rows[key] == [REFUSED]
    for key in joins - refused:
        assert [r[:2] for r in rows[key]] == [("ACTIVE", "ACTIVE")]
    # No number is kept that no port uses.
    assert await numbers_kept(stage) == {rows[key][0][-1] for key in joins - refused}

    # The retry: refused again while no number is free, and joined once one is.
    stage.membership_calls.clear()
    await stage.tick(*joins)
    assert stage.membership_calls == []
    rows = await stage.live_rows()
    assert all(rows[key] == [(*REFUSED[:3], 2, *REFUSED[4:])] for key in refused)
    async with stage.sessions() as s:
        await s.execute(
            update(VlanAssignment)
            .where(VlanAssignment.reservation_id == stage.filler)
            .values(status="RELEASED")
        )
        await s.commit()
    await stage.tick(*joins)
    assert sorted((s, p) for _a, s, p, _n in stage.membership_calls) == sorted(refused)
    rows = await stage.live_rows()
    assert {(k, r[0]) for k, held in rows.items() for r in held} == {(k, "ACTIVE") for k in joins}


# --- the row the port had ---


async def released_allocation(stage, switch) -> uuid.UUID:
    va = await stage.allocation(stage.a, OLD_NUMBER, switch)
    async with stage.sessions() as s:
        await s.execute(
            update(VlanAssignment).where(VlanAssignment.id == va).values(status="RELEASED")
        )
        await s.commit()
    return va


async def test_a_join_refused_again_is_recorded_on_the_same_row(stage):
    await stage.fill(stage.s1)
    for attempts in (1, 2, 3):
        assert await stage.event((stage.s1, P1)) == "ack"
        assert await stage.live_rows() == {(stage.s1, P1): [(*REFUSED[:3], attempts, *REFUSED[4:])]}
    assert await stage.stamped() == 3 and stage.membership_calls == []


async def test_a_pending_join_keeps_the_released_allocation_it_names(stage):
    """As in the retry: only the reason and the attempts change."""
    va = await released_allocation(stage, stage.s1)
    await stage.fill(stage.s1)
    row = await stage.failed_row(
        stage.a, stage.s1, P1, "ACTIVE", va, last_error=JOIN_LOST_ALLOCATION_RELEASED
    )
    assert await stage.event((stage.s1, P1)) == "ack"
    assert await stage.written(row) == ("FAILED", "ACTIVE", 3, REASON, None, va)
    assert len(await stage.rows_of_port(stage.a, stage.s1, P1)) == 1


async def test_of_two_pending_joins_the_oldest_records_the_refusal(stage):
    """The first of the port's rows in the one order every pick takes (WIRE-L2-7)."""
    va = await released_allocation(stage, stage.s1)
    await stage.fill(stage.s1)
    newer = await stage.failed_row(stage.a, stage.s1, P1, "ACTIVE", va, age=1)
    oldest = await stage.failed_row(stage.a, stage.s1, P1, "ACTIVE")
    before = await stage.written(newer)
    assert await stage.event((stage.s1, P1)) == "ack"
    assert await stage.written(oldest) == ("FAILED", "ACTIVE", 3, REASON, None, NIL)
    assert await stage.written(newer) == before


async def test_a_pending_join_on_a_number_out_of_reach_is_parked_there(stage):
    """A pinned pending join names an ACTIVE allocation that no longer reaches the switch. It
    becomes an owed removal on that number, and a new row records the refusal."""
    va = await stage.allocation(stage.a, OLD_NUMBER, stage.s2)
    await stage.member(stage.s2, P2, va)
    await stage.fill(stage.s1)
    pinned = f"{WIRING_UNRESOLVABLE_REASON}: L2 switch not found"
    row = await stage.failed_row(stage.a, stage.s1, P1, "ACTIVE", va, last_error=pinned)
    ports = ((stage.s1, P1), (stage.s2, P2))
    assert await stage.event(*ports) == "ack"
    assert await stage.written(row) == (
        "FAILED",
        "RELEASED",
        0,
        JOIN_MOVED_PENDING_REMOVAL,
        None,
        va,
    )
    assert (await stage.live_rows())[(stage.s1, P1)][1] == REFUSED
    await stage.tick(*ports)
    assert stage.membership_calls == [("remove_from_vlan", stage.s1, P1, OLD_NUMBER)]
    assert await stage.va_status(va) == "ACTIVE"


async def test_a_pending_join_that_names_no_allocation_records_it_for_one_out_of_reach(stage):
    va = await stage.allocation(stage.a, OLD_NUMBER, stage.s2)
    await stage.member(stage.s2, P2, va)
    await stage.fill(stage.s1)
    pinned = f"{WIRING_UNRESOLVABLE_REASON}: L2 switch not found"
    oldest = await stage.failed_row(stage.a, stage.s1, P1, "ACTIVE", va, last_error=pinned)
    unnumbered = await stage.failed_row(stage.a, stage.s1, P1, "ACTIVE", age=1)
    before = await stage.written(oldest)
    assert await stage.event((stage.s1, P1), (stage.s2, P2)) == "ack"
    assert await stage.written(oldest) == before
    assert await stage.written(unnumbered) == ("FAILED", "ACTIVE", 3, REASON, None, NIL)
    assert len(await stage.rows_of_port(stage.a, stage.s1, P1)) == 2


async def test_an_owed_removal_keeps_its_row_beside_the_refused_join(stage):
    va = await released_allocation(stage, stage.s1)
    await stage.fill(stage.s1)
    row = await stage.failed_row(stage.a, stage.s1, P1, "RELEASED", va)
    before = await stage.written(row)
    assert await stage.event((stage.s1, P1)) == "ack"
    assert await stage.written(row) == before
    assert (await stage.live_rows())[(stage.s1, P1)][1] == REFUSED


async def test_a_port_that_owes_a_lost_join_s_removal_gets_no_second_row(stage):
    """That row becomes the pending join once the removal succeeded, and is joined then."""
    va = await released_allocation(stage, stage.s1)
    await stage.fill(stage.s1)
    row = await stage.failed_row(
        stage.a, stage.s1, P1, "RELEASED", va, last_error=JOIN_UNDO_PENDING_REMOVAL
    )
    before = await stage.written(row)
    port = (stage.s1, P1)
    assert await stage.event(port) == "ack"
    assert await stage.written(row) == before
    assert await stage.rows_of_port(stage.a, *port) == [row]
    await stage.tick(port)
    await stage.tick(port)
    assert (await stage.written(row))[:2] == ("FAILED", "ACTIVE")
    assert (await stage.written(row))[3] == REASON
    await stage.free_number(OLD_NUMBER + 1)
    await stage.tick(port)
    assert (await stage.written(row))[:2] == ("ACTIVE", "ACTIVE")


async def test_a_join_another_pass_drives_is_left_to_it(stage):
    claimed = datetime.now(timezone.utc) + timedelta(minutes=5)
    await stage.fill(stage.s1)
    row = await stage.failed_row(
        stage.a, stage.s1, P1, "ACTIVE", last_error=JOIN_STARTED, claimed_until=claimed
    )
    before = await stage.written(row)
    assert await stage.event((stage.s1, P1)) == "ack"
    assert await stage.written(row) == before
    assert await stage.rows_of_port(stage.a, stage.s1, P1) == [row]


async def test_a_save_without_the_port_settles_the_refused_join_undriven(stage):
    await stage.fill(stage.s1)
    await stage.event((stage.s1, P1))
    assert await stage.event() == "ack"
    assert await stage.live_rows() == {} and stage.membership_calls == []


@pytest.mark.parametrize("tick", ["joined", "is_joining", "failed"])
async def test_a_save_without_the_port_is_applied_again_when_a_tick_joins_it_meanwhile(stage, tick):
    """The tick read the fork before that save, and starts the join after the save read the
    row. The stamped save leaves the port in no number."""
    port = (stage.s1, P1)
    row = await stage.failed_row(stage.a, *port, "ACTIVE", last_error=REASON)
    real, ran = nats_consumer._vlan_ids_for, []

    async def _joined_after_the_saves_read(*args):
        if not ran:
            ran.append(True)
            stage.refuse = {(stage.s1, "add_to_vlan")} if tick == "failed" else set()
            await stage.tick(port)
            stage.refuse = set()
            if tick == "is_joining":
                claimed = datetime.now(timezone.utc) + timedelta(minutes=5)
                started = {"last_error": JOIN_STARTED, "claimed_until": claimed}
                async with stage.sessions() as s:
                    held = update(L2PortAssignment).where(L2PortAssignment.id == row)
                    await s.execute(held.values(status="FAILED", **started))
                    await s.commit()
        return await real(*args)

    with patch.object(nats_consumer, "_vlan_ids_for", _joined_after_the_saves_read):
        assert await stage.event() == "nak"
    assert await stage.stamped() is None and (await stage.written(row))[1] == "ACTIVE"
    if tick == "is_joining":
        assert await stage.event(delivery=2) == "nak"  # still the holder's
        async with stage.sessions() as s:
            held = update(L2PortAssignment).where(L2PortAssignment.id == row)
            await s.execute(held.values(claimed_until=None))
            await s.commit()
    assert await stage.event(delivery=3) == "ack"
    assert await stage.live_rows() == {} and await numbers_kept(stage) == set()
    assert stage.membership_calls[-1][:3] == ("remove_from_vlan", *port)


@pytest.mark.parametrize("tick", ["joined", "is_joining", "failed"])
async def test_a_save_without_the_port_removes_it_when_a_tick_moved_its_join_to_a_new_number(
    stage, tick
):
    """The row the save read names a RELEASED allocation. A tick that read the fork before
    that save joins the port on a new one before the save comes to the row."""
    port = (stage.s1, P1)
    va = await released_allocation(stage, stage.s1)
    row = await stage.failed_row(stage.a, *port, "ACTIVE", va, last_error=REASON)
    real, ran = l2_membership_service.park_stale_l2_build_unless_number_held, []

    async def _joined_before_the_park(*args, **kwargs):
        if not ran:
            ran.append(True)
            stage.refuse = {(stage.s1, "add_to_vlan")} if tick == "failed" else set()
            await stage.tick(port)
            stage.refuse = set()
            if tick == "is_joining":
                claimed = datetime.now(timezone.utc) + timedelta(minutes=5)
                started = {"last_error": JOIN_STARTED, "claimed_until": claimed}
                async with stage.sessions() as s:
                    held = update(L2PortAssignment).where(L2PortAssignment.id == row)
                    await s.execute(held.values(status="FAILED", **started))
                    await s.commit()
        return await real(*args, **kwargs)

    with patch.object(
        l2_membership_service, "park_stale_l2_build_unless_number_held", _joined_before_the_park
    ):
        answer = await stage.event()
    assert ran and answer == ("ack" if tick == "failed" else "nak")
    if tick == "is_joining":
        async with stage.sessions() as s:
            held = update(L2PortAssignment).where(L2PortAssignment.id == row)
            await s.execute(held.values(claimed_until=None))
            await s.commit()
    if tick == "failed":  # the row owes the removal from the new number
        await stage.tick()
    else:
        assert await stage.event(delivery=2) == "ack"
    assert await stage.stamped() == stage.version
    assert await stage.live_rows() == {} and await numbers_kept(stage) == set()
    assert stage.membership_calls[-1][:3] == ("remove_from_vlan", *port)


async def test_a_save_without_the_port_removes_one_a_tick_joined_on_the_number_it_read(stage):
    """The removal names the number the port is in, so the save need not be applied again."""
    port = (stage.s1, P1)
    va = await stage.allocation(stage.a, OLD_NUMBER, stage.s1)
    await stage.failed_row(stage.a, *port, "ACTIVE", va)
    real = l2_membership_service.park_stale_l2_build_unless_number_held

    async def _joined_before_the_park(*args, **kwargs):
        await stage.tick(port)
        return await real(*args, **kwargs)

    with patch.object(
        l2_membership_service, "park_stale_l2_build_unless_number_held", _joined_before_the_park
    ):
        assert await stage.event() == "ack"
    assert [c[0] for c in stage.membership_calls] == ["add_to_vlan", "remove_from_vlan"]
    assert await stage.live_rows() == {} and await numbers_kept(stage) == set()


async def test_at_the_attempts_cap_no_tick_drives_it_and_a_save_does(stage, monkeypatch):
    monkeypatch.setattr(settings, "wiring_retry_max_attempts", 2)
    port = (stage.s1, P1)
    await stage.fill(stage.s1)
    await stage.event(port)
    await stage.tick(port)
    await stage.free_number(OLD_NUMBER)
    await stage.tick(port)
    assert stage.membership_calls == []
    await stage.event(port)
    assert stage.membership_calls == [("add_to_vlan", *port, OLD_NUMBER)]


async def test_a_save_with_every_join_refused_still_defines_a_new_switch_between(stage):
    """The reservation's allocation in the open component gains a switch its wires cross."""
    va = await stage.allocation(stage.a, OLD_NUMBER, stage.s1)
    await stage.member(stage.s1, P1, va)
    await stage.fill(stage.s2)
    stage.trunks = [(stage.s1, stage.s1b)]
    assert await stage.event((stage.s1, P1), (stage.s2, P2)) == "ack"
    assert (await stage.live_rows())[(stage.s2, P2)] == [REFUSED]
    assert stage.defined_on == {stage.s1b} and stage.membership_calls == []


async def test_the_retry_defines_the_vlan_on_the_switches_between_the_ports(stage):
    """The version is stamped, so no later pass of this save defines the VLAN on a switch
    the traffic only crosses (WIRE-VLAN-7)."""
    port = (stage.s1, P1)
    stage.trunks = [(stage.s1, stage.s1b)]
    await stage.fill(stage.s1)
    await stage.event(port)
    assert stage.defined_on == set()
    await stage.free_number(OLD_NUMBER)
    await stage.tick(port)
    assert stage.membership_calls == [("add_to_vlan", *port, OLD_NUMBER)]
    assert stage.defined_on == {stage.s1, stage.s1b}


async def scope_of_a(stage, switches=None) -> list[str]:
    """The definition scope of A's one ACTIVE allocation, set to `switches` first if given."""
    async with stage.sessions() as s:
        [va] = await s.scalars(
            select(VlanAssignment).where(
                VlanAssignment.reservation_id == uuid.UUID(stage.a),
                VlanAssignment.status == "ACTIVE",
            )
        )
        if switches is not None:
            va.switch_device_ids = switches
            await s.commit()
        return va.switch_device_ids


async def test_a_retry_adds_to_the_scope_a_newer_save_stamped_beside_it(stage):
    """The retry read the fork before that save. The save reads the scope back for its define,
    and finds the switch it stamped."""
    port = (stage.s1, P1)
    await stage.failed_row(stage.a, *port, "ACTIVE", last_error=REASON)

    async def _newer_save(_reservation_id, _refusal):
        await scope_of_a(stage, [stage.s1b])

    with after_each_pick(_newer_save):
        await stage.tick(port)
    assert await scope_of_a(stage) == sorted([stage.s1, stage.s1b])
    assert stage.defined_on == {stage.s1, stage.s1b}


async def test_a_retry_whose_lookup_of_a_switch_between_fails_takes_no_number(stage, monkeypatch):
    """The switches of the fork are looked up before the pick, so no allocation is written."""
    port = (stage.s1, P1)
    stage.trunks = [(stage.s1, stage.s1b)]
    row = await stage.failed_row(stage.a, *port, "ACTIVE", last_error=REASON)
    before = await stage.written(row)
    real = stage.fabric_id

    async def _fabric(switch_id):
        if str(switch_id) == stage.s1b:
            raise TransientUpstreamError("cabling is out")
        return await real(switch_id)

    monkeypatch.setattr(stage, "fabric_id", _fabric)
    await stage.tick(port)
    assert await numbers_kept(stage) == set()
    assert await stage.written(row) == before and stage.membership_calls == []


async def test_a_retry_widens_an_allocation_that_serves_two_components_for_both(stage):
    """A cable change split the component the allocation was assigned in."""
    va = await stage.allocation(stage.a, OLD_NUMBER, stage.s1)
    async with stage.sessions() as s:
        (await s.get(VlanAssignment, va)).switch_device_ids = [stage.s1, stage.s2]
        await s.commit()
    stage.third_fabric = await stage.fabric_id(stage.s2)
    stage.trunks = [(stage.s1, stage.s1b), (stage.s2, stage.s3)]
    ports = ((stage.s1, P1), (stage.s2, P2))
    for port in ports:
        await stage.failed_row(stage.a, *port, "ACTIVE", last_error=REASON)
    await stage.tick(*ports)
    assert await scope_of_a(stage) == sorted([stage.s1, stage.s1b, stage.s2, stage.s3])
    assert stage.defined_on == {stage.s1b, stage.s2, stage.s3}  # s1 has it already


async def test_a_retry_widens_the_allocation_of_each_component_it_joins_a_port_in(stage):
    stage.third_fabric = await stage.fabric_id(stage.s2)
    stage.trunks = [(stage.s1, stage.s1b), (stage.s2, stage.s3)]
    ports = ((stage.s1, P1), (stage.s2, P2))
    for port in ports:
        await stage.failed_row(stage.a, *port, "ACTIVE", last_error=REASON)
    await stage.tick(*ports)
    assert len(await numbers_kept(stage)) == 2
    assert stage.defined_on == {stage.s1, stage.s1b, stage.s2, stage.s3}


async def test_a_released_allocation_is_not_widened(stage):
    """Its switches still say which components a removal owed on it holds the number in."""
    va = await released_allocation(stage, stage.s1)
    async with stage.sessions() as s:
        await vlan_service.widen_definition_scope(s, va, {stage.s2})
    async with stage.sessions() as s:
        assert (await s.get(VlanAssignment, va)).switch_device_ids == [stage.s1]


# --- beside the end of the reservation, and beside a tick ---


@pytest.mark.parametrize("end", ["never", "before_the_pick", "after_the_pick", "ending"])
async def test_a_number_taken_before_a_failed_lookup_is_released_or_named(stage, monkeypatch, end):
    """Two components. The first join is assigned a number; the pick for the second then has
    to look up the switch of an allocation written meanwhile, and cabling does not answer."""
    ports = ((stage.s1, P1), (stage.s2, P2))
    for port in ports:
        await stage.failed_row(stage.a, *port, "ACTIVE", last_error=REASON)
    unknown, real, picks, cabling_is_out = str(uuid.uuid4()), stage.fabric_id, [], [True]

    async def _fabric(switch_id):
        if str(switch_id) == unknown and cabling_is_out:
            raise TransientUpstreamError("cabling is out")
        return await real(switch_id)

    async def _end():
        await stage.freeze()
        if end != "ending":
            await stage.teardown()

    async def _after(_reservation_id, refusal):
        picks.append(refusal)
        if len(picks) == 1:
            await stage.allocation(str(stage.filler), OLD_NUMBER, unknown, fabric=uuid.uuid4())
            assert len(await numbers_kept(stage)) == 1
            if end in ("after_the_pick", "ending"):
                await _end()

    async def _numbers(*args, **kwargs):
        if end == "before_the_pick" and not picks:
            await _end()
        return await resolve(*args, **kwargs)

    resolve = l2_join_numbers.resolve_add_allocations
    monkeypatch.setattr(stage, "fabric_id", _fabric)
    monkeypatch.setattr(l2_join_numbers, "resolve_add_allocations", _numbers)
    with after_each_pick(_after):
        await stage.tick(*ports)
    assert picks[0] is None and isinstance(picks[1], TransientUpstreamError)
    if end == "ending":
        await stage.teardown()
    if end != "never":
        assert await numbers_kept(stage) == set() and await stage.live_rows() == {}
        return
    cabling_is_out.clear()
    await stage.tick(*ports)
    rows = await stage.live_rows()
    assert await numbers_kept(stage) == {rows[port][0][-1] for port in ports}


async def test_the_end_after_the_refusal_settles_the_row_undriven(stage):
    """No switch was asked for the port, so no removal is owed."""
    await stage.fill(stage.s1)
    await stage.event((stage.s1, P1))
    await stage.freeze()
    await stage.teardown()
    assert await stage.live_rows() == {} and stage.membership_calls == []


@pytest.mark.parametrize("reason", ["create_vlan failed: boom", WIRING_UNRESOLVABLE_REASON])
@pytest.mark.parametrize("names", ["none", "a_released_one"])
async def test_a_join_never_started_when_its_reservation_ended_keeps_the_allocation_it_had(
    stage, reason, names
):
    """A retry took a number for the join, and a step before the join failed. Its record comes
    after the teardown read the row and before the teardown settles it."""
    port = (stage.s1, P1)
    had = NIL if names == "none" else await released_allocation(stage, stage.s1)
    row = await stage.failed_row(stage.a, *port, "ACTIVE", had, last_error=REASON)
    taken = await stage.allocation(stage.a, OLD_NUMBER + 1, stage.s1)
    await stage.freeze()
    real, wrote = nats_consumer._vlan_ids_for, []

    async def _failure_after_the_read(*args):
        if not wrote:
            async with stage.sessions() as s:
                await l2_membership_service.record_l2_failed(
                    s, stage.a, taken, stage.s1, P1, 1, reason,
                    intended="ACTIVE", row_id=row, claims=WiringRowClaims(),
                )  # fmt: skip
            wrote.append(await stage.written(row))
        return await real(*args)

    with patch.object(nats_consumer, "_vlan_ids_for", _failure_after_the_read):
        await stage.teardown()
    assert wrote == [("FAILED", "ACTIVE", 3, reason, None, had)]
    assert await stage.live_rows() == {} and await numbers_kept(stage) == set()


async def test_a_join_never_started_on_a_live_reservation_names_the_number_taken_for_it(stage):
    row = await stage.failed_row(stage.a, stage.s1, P1, "ACTIVE", last_error=REASON)
    taken = await stage.allocation(stage.a, OLD_NUMBER, stage.s1)
    args = (stage.a, taken, stage.s1, P1, 1, "create_vlan failed: boom")
    async with stage.sessions() as s:
        await l2_membership_service.record_l2_failed(
            s, *args, intended="ACTIVE", row_id=row, claims=WiringRowClaims()
        )
    assert (await stage.written(row))[-1] == taken and await numbers_kept(stage) == {taken}


@pytest.mark.parametrize("pending", [False, True])
async def test_a_save_whose_reservation_ended_meanwhile_records_no_refusal(stage, pending):
    """The end is complete between the refusal and its record. A row written now is
    read by no teardown and driven by no retry."""
    await stage.fill(stage.s1)
    if pending:
        await stage.failed_row(stage.a, stage.s1, P1, "ACTIVE")
    ended = []

    async def _end(_reservation_id, refusal):
        if refusal is not None and not ended:
            ended.append(True)
            await stage.freeze()
            if pending:
                return
            await stage.teardown()

    with after_each_pick(_end):
        await stage.event((stage.s1, P1))
    assert ended
    if pending:  # as it was, for the teardown that follows the freeze
        [row] = (await stage.live_rows())[(stage.s1, P1)]
        assert row[:4] == ("FAILED", "ACTIVE", "add_to_vlan failed: boom", 2)
        await stage.teardown()
    assert await stage.live_rows() == {} and stage.membership_calls == []


@pytest.mark.parametrize("tick", ["is_refused", "joins", "fails"])
async def test_a_tick_that_wrote_the_row_after_the_refusal_is_not_overwritten(stage, tick):
    port = (stage.s1, P1)
    await stage.fill(stage.s1)
    row = await stage.failed_row(stage.a, *port, "ACTIVE")
    left = []

    async def _overtake(_reservation_id, refusal):
        if refusal is None or left:
            return
        left.append(None)
        if tick != "is_refused":
            await stage.free_number(OLD_NUMBER)
        if tick == "fails":
            stage.refuse = {(stage.s1, "add_to_vlan")}
        await stage.tick(port)
        left[0] = await stage.written(row)

    with after_each_pick(_overtake):
        assert await stage.event(port) == "ack"
    assert await stage.written(row) == left[0]
    assert await stage.rows_of_port(stage.a, *port) == [row]
    assert left[0][0] == ("ACTIVE" if tick == "joins" else "FAILED")


@pytest.mark.parametrize(
    "change", [{"attempts": 3}, {"last_error": "other"}, {"vlan_assignment_id": uuid.uuid4()}]
)
async def test_a_refusal_is_recorded_only_on_the_row_as_read(stage, change):
    """Any one of the three tells a newer outcome: a second refusal differs from the first
    in the attempts alone."""
    row = await stage.failed_row(stage.a, stage.s1, P1, "ACTIVE", last_error=REASON)
    read = await stage.get(row)
    async with stage.sessions() as s:
        await s.execute(update(L2PortAssignment).where(L2PortAssignment.id == row).values(**change))
        await s.commit()
    before = await stage.written(row)
    args = (stage.factory(), stage.a, stage.s1, P1, REASON)
    kwargs = {"claims": WiringRowClaims()}
    await record_refused_join(*args, read=read, **kwargs)
    assert await stage.written(row) == before
    await record_refused_join(*args, read=await stage.get(row), **kwargs)
    assert (await stage.written(row))[2:4] == (before[2] + 1, REASON)


@pytest.mark.parametrize("released", [False, True])
@pytest.mark.parametrize("first", ["tick", "save"])
async def test_a_tick_that_read_an_older_fork_leaves_the_refused_port_a_join(
    stage, first, released
):
    """One save dropped the port and the next, which is refused a number, puts it back. A tick
    that read the fork between them settles the pending join, before the refusal is recorded
    or after it. The save is stamped, and the port has a pending join for the retry."""
    port = (stage.s1, P1)
    va = await released_allocation(stage, stage.s1) if released else NIL
    await stage.fill(stage.s1)
    await stage.failed_row(stage.a, *port, "ACTIVE", va, last_error=REASON)
    ran = []

    async def _tick(_reservation_id, refusal):
        if refusal is not None and not ran:
            ran.append(True)
            await stage.tick()

    real = nats_consumer._derive_l2_memberships

    async def _save_after_the_ticks_read(wires, ctx):
        wanted = await real(wires, ctx)
        if not ran:
            ran.append(True)
            assert await stage.event(port) == "ack"
        return wanted

    if first == "tick":
        with after_each_pick(_tick):
            assert await stage.event(port) == "ack"
    else:
        with patch.object(nats_consumer, "_derive_l2_memberships", _save_after_the_ticks_read):
            await stage.tick()
    assert ran and await stage.stamped() == stage.version
    assert ("FAILED", "ACTIVE", REASON) in [r[:3] for r in (await stage.live_rows())[port]]
    await stage.free_number(OLD_NUMBER + 1)
    for _ in range(3):
        await stage.tick(port)
    assert [r[0] for r in (await stage.live_rows())[port]] == ["ACTIVE"]


async def test_the_port_s_other_pending_join_out_of_reach_is_parked_when_the_first_is_gone(stage):
    """The older pending join the save read is released before its record. The port's other one
    names an ACTIVE allocation out of the component's reach, with a pinned reason."""
    va = await stage.allocation(stage.a, OLD_NUMBER, stage.s2)
    await stage.member(stage.s2, P2, va)
    await stage.fill(stage.s1)
    pinned = f"{WIRING_UNRESOLVABLE_REASON}: L2 switch not found"
    other = await stage.failed_row(stage.a, stage.s1, P1, "ACTIVE", va, age=1, last_error=pinned)
    oldest = await stage.failed_row(stage.a, stage.s1, P1, "ACTIVE")

    async def _released(_reservation_id, _refusal):
        async with stage.sessions() as s:
            row = update(L2PortAssignment).where(L2PortAssignment.id == oldest)
            await s.execute(row.values(status="RELEASED", intended="RELEASED", last_error=None))
            await s.commit()

    with after_each_pick(_released):
        assert await stage.event((stage.s1, P1), (stage.s2, P2)) == "ack"
    assert (await stage.written(other))[:2] == ("FAILED", "RELEASED")
    assert (await stage.written(other))[3] == JOIN_MOVED_PENDING_REMOVAL
    assert (await stage.live_rows())[(stage.s1, P1)][1] == REFUSED


@pytest.mark.parametrize("released", [False, True])
async def test_a_tick_leaves_an_unwanted_join_another_pass_holds(stage, released, caplog):
    """The hold came after the tick read the row, and changed nothing else on it. The tick
    does not log it as released."""
    va = await released_allocation(stage, stage.s1) if released else NIL
    row = await stage.failed_row(stage.a, stage.s1, P1, "ACTIVE", va)
    real = nats_consumer._derive_l2_memberships
    until = datetime.now(timezone.utc) + timedelta(minutes=5)

    async def _held_after_the_ticks_read(wires, ctx):
        async with stage.sessions() as s:
            held = update(L2PortAssignment).where(L2PortAssignment.id == row)
            await s.execute(held.values(claimed_until=until))
            await s.commit()
        return await real(wires, ctx)

    with patch.object(nats_consumer, "_derive_l2_memberships", _held_after_the_ticks_read):
        await stage.tick()
    assert (await stage.written(row))[:2] == ("FAILED", "ACTIVE")
    assert (await stage.get(row)).claimed_until is not None
    assert "released directly with no driver call" not in caplog.text


async def test_a_released_row_is_not_as_read_with_no_reason_to_tell_it_by(stage):
    """A pending join with no reason is released: its attempts and reason stay the same."""
    row = await stage.failed_row(stage.a, stage.s1, P1, "ACTIVE", last_error=None, attempts=0)
    read = await stage.get(row)
    await stage.tick()
    assert (await stage.written(row))[0] == "RELEASED"
    async with stage.sessions() as s:
        assert not await is_as_read(s, read)


async def test_a_tick_that_read_an_older_fork_leaves_a_newer_save_s_failed_join(stage):
    """The same with a number: the switch refuses the join of the save that puts the port back."""
    port = (stage.s1, P1)
    va = await released_allocation(stage, stage.s1)
    await stage.failed_row(stage.a, *port, "ACTIVE", va)
    real = nats_consumer._derive_l2_memberships
    ran = []

    async def _save_after_the_ticks_read(wires, ctx):
        wanted = await real(wires, ctx)
        if not ran:
            ran.append(True)
            stage.refuse = {(stage.s1, "add_to_vlan")}
            assert await stage.event(port) == "ack"
            stage.refuse = set()
        return wanted

    with patch.object(nats_consumer, "_derive_l2_memberships", _save_after_the_ticks_read):
        await stage.tick()
    assert [r[:2] for r in (await stage.live_rows())[port]] == [("FAILED", "ACTIVE")]
    await stage.tick(port)
    assert [r[0] for r in (await stage.live_rows())[port]] == ["ACTIVE"]


# --- what still ends the pass ---


async def test_a_number_lost_to_concurrent_writers_is_redelivered(stage):
    """WIRE-VLAN-2: nothing is driven, recorded, or stamped, and the redelivery applies it
    all. A free number exists, and the redelivery is seconds away."""
    va = await stage.allocation(stage.a, OLD_NUMBER, stage.s2)
    await stage.member(stage.s2, P1, va)
    before = await stage.live_rows()
    lost = []

    async def _lose(_reservation_id, _refusal):
        if not lost:
            lost.append(True)
            raise VlanAllocationContended("lost")

    with after_each_pick(_lose):
        assert await stage.event((stage.s1, P1), routed=True) == "nak"
        assert await stage.stamped() is None
        assert await stage.live_rows() == before and stage.membership_calls == []
        assert await stage.event((stage.s1, P1), routed=True, delivery=2) == "ack"
    assert stage.dead_letters == [] and await stage.stamped() == 1
    assert list(await stage.live_rows()) == [(stage.s1, P1)]


async def test_an_unanswered_fabric_lookup_is_redelivered(stage, monkeypatch):
    """The open component's lookup fails after the full one's was answered."""
    await stage.fill(stage.s1)
    real = stage.fabric_id

    async def _fabric(switch_id):
        if str(switch_id) == stage.s2:
            raise TransientUpstreamError("cabling is out")
        return await real(switch_id)

    monkeypatch.setattr(stage, "fabric_id", _fabric)
    assert await stage.event((stage.s1, P1), (stage.s2, P2)) == "nak"
    assert await stage.live_rows() == {} and await stage.stamped() is None


# --- what an operator sees ---


async def test_each_refused_join_of_a_save_is_logged_once(stage, caplog):
    await stage.fill(stage.s1)
    ports = {(stage.s1, P1), (stage.s1, P3), (stage.s1b, P4)}
    await stage.event(*ports, (stage.s2, P2))
    lines = [
        (r.reservation_id, r.switch_id)
        for r in caplog.records
        if getattr(r, "action", None) == SAVE_ALLOCATION_REFUSED_ACTION
    ]
    assert sorted(lines) == sorted((stage.a, switch) for switch, _port in ports)
