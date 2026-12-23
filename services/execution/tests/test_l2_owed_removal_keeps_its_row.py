"""An owed L2 removal keeps its own row when its port joins again (issues #2132, #2125).

A row that owes the removal of its port from its allocation's number (FAILED, intended
RELEASED) is the only record that the removal is still owed. Since #2132 no writer moves
such a row onto another allocation or turns it into a join there: a join, a frozen park,
an owed write, or a build failure that names another allocation for the port writes a row
of its own, so the port holds the owed removal on N1 beside the new row on N2 (the
one-live-row key includes the allocation, WIRE-LEDGER-3). The retry, the terminal
teardown, and the admin re-drive then finish the removal from N1, and a removal of a
number the port holds live through a membership (the join on N2, when N2 has N1's
number) is settled with no driver call.

Since #2125 every L2 retry op carries the id of the row it was built from, so with two
due rows of one port on two allocations each op's claim and failure land on its own row.
"""

import uuid
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.vlan_assignment import VlanAssignment
from app.services.l2_membership_service import (
    FROZEN_JOIN_PENDING_REMOVAL,
    JOIN_LOST_ALLOCATION_RELEASED,
    JOIN_UNDO_PENDING_REMOVAL,
    TEARDOWN_PENDING_VLAN_REMOVAL,
    record_l2_failed,
    record_l2_membership_active,
    settle_undone_join,
    supersede_l2_release_if_reclaimed,
)
from app.services.nats_consumer import WIRING_STALE_BUILD_REASON
from app.services.vlan_service import VLAN_MAX, _derive_vlan_id
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._driver_audit import no_retry_backoff
from tests._upstream_stub import StubUpstreamReader, always

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _db_session_factory():
    class _Ctx:
        async def __aenter__(self):
            self._session = TestSessionLocal()
            return self._session

        async def __aexit__(self, *args):
            await self._session.close()

    return lambda: _Ctx()


SW = str(uuid.uuid4())
DUT = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())
RES_ID = str(uuid.uuid4())
OTHER_RES = str(uuid.uuid4())
FABRIC = uuid.uuid4()
PORT = "0/0/1"

# The number a fresh allocation of RES_ID takes (its preferred number, WIRE-VLAN-2), and
# a different number for the owed removal's allocation, so a drive of one cannot pass
# for the other. RES_ID is drawn per session, so both are derived, never literals.
PREFERRED_VLAN = _derive_vlan_id(RES_ID)
OLD_VLAN = PREFERRED_VLAN + 1 if PREFERRED_VLAN < VLAN_MAX else PREFERRED_VLAN - 1
OTHER_VLAN = next(n for n in (777, 778, 779) if n not in (PREFERRED_VLAN, OLD_VLAN))

SWITCH_DATA = {
    "id": SW,
    "name": "L2",
    "template_id": "tmpl-1",
    "driver_id": DRIVER_ID,
    "driver_sha256": "sha",
    "driver_filename": "driver.zip",
    "connection_type": "Layer 2 Switch",
    "field_data": {"ip": "10.0.0.1"},
}
TEMPLATE_DATA = {"id": "tmpl-1", "name": "L2 Template", "sections": []}
SUCCESS = {"success": True, "output": {"result": True}, "error": None, "duration_ms": 5}
FAILURE = {"success": False, "output": None, "error": "boom", "duration_ms": 1}
WIRE = {
    "device_a_id": DUT,
    "port_a": "eth0",
    "device_b_id": SW,
    "port_b": PORT,
    "layer": "L1",
    "physical_connection_id": None,
    "edge_key": None,
}

# The reasons a row owing a removal carries: a plain failed leave (the issue's case), a
# parked stale build, a teardown park, a frozen join, and a lost join's owed undo.
OWED_REASONS = {
    "plain_leave": "remove_from_vlan failed: boom",
    "stale_build": WIRING_STALE_BUILD_REASON,
    "teardown": TEARDOWN_PENDING_VLAN_REMOVAL,
    "frozen_join": FROZEN_JOIN_PENDING_REMOVAL,
    "owed_undo": JOIN_UNDO_PENDING_REMOVAL,
}


def _recorder(fail=lambda action, vlan: False):
    """(execute_fn, calls): calls records (action, port, vlan_id) per driver call; an
    (action, vlan) for which `fail` answers True gets a driver failure."""
    calls = []

    def execute_fn(driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        calls.append((action, mk.get("port"), mk.get("vlan_id")))
        return FAILURE if fail(action, mk.get("vlan_id")) else SUCCESS

    return execute_fn, calls


def _ops(calls):
    """The membership driver calls, an in-line retry's repeats collapsed into one."""
    out = []
    for c in calls:
        if c[0] in ("add_to_vlan", "remove_from_vlan") and (not out or out[-1] != c):
            out.append(c)
    return out


def _patches(execute_fn, fork_wires=None):
    async def _device(device_id, client=None):
        if str(device_id) == SW:
            return SWITCH_DATA
        return {"id": str(device_id), "name": "dut", "connection_type": "Server", "field_data": {}}

    stack = ExitStack()
    stack.enter_context(
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/d"))
    )
    stack.enter_context(
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn)
    )
    stack.enter_context(
        patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=FABRIC))
    )
    stack.enter_context(no_retry_backoff())
    stack.reader = StubUpstreamReader(
        devices=_device,
        templates=always(TEMPLATE_DATA),
        fork_intents=always([WIRE] if fork_wires is None else fork_wires),
    )
    return stack


async def _alloc(vlan_id, *, status="ACTIVE", reservation_id=RES_ID):
    async with TestSessionLocal() as s:
        va = VlanAssignment(
            reservation_id=uuid.UUID(reservation_id),
            fabric_id=FABRIC,
            vlan_id=vlan_id,
            switch_device_ids=[SW],
            defined_switch_ids=[SW] if status == "ACTIVE" else [],
            created_switch_ids=[],
            status=status,
        )
        s.add(va)
        await s.commit()
        return va.id


async def _row(va_id, *, status="FAILED", intended="RELEASED", attempts=2, err=None, res=RES_ID):
    async with TestSessionLocal() as s:
        row = L2PortAssignment(
            reservation_id=uuid.UUID(res),
            vlan_assignment_id=va_id,
            switch_device_id=uuid.UUID(SW),
            port=PORT,
            status=status,
            intended=intended,
            attempts=attempts,
            last_error=err,
        )
        s.add(row)
        await s.commit()
        return row.id


async def _state(frozen):
    async with TestSessionLocal() as s:
        s.add(ReservationWiringState(reservation_id=uuid.UUID(RES_ID), frozen=frozen))
        await s.commit()


async def _get(row_id):
    async with TestSessionLocal() as s:
        return await s.get(L2PortAssignment, row_id)


async def _live_rows(res=RES_ID):
    """The port's live rows of `res`, keyed by allocation."""
    async with TestSessionLocal() as s:
        rows = (
            (
                await s.execute(
                    select(L2PortAssignment).where(
                        L2PortAssignment.reservation_id == uuid.UUID(res),
                        L2PortAssignment.status != "RELEASED",
                    )
                )
            )
            .scalars()
            .all()
        )
    return {r.vlan_assignment_id: r for r in rows}


def _values(row):
    return (row.status, row.intended, row.vlan_assignment_id, row.attempts, row.last_error)


async def _owed(reason="plain_leave", *, n1_status="RELEASED", n1_vlan=OLD_VLAN):
    """A row owing the removal of PORT from N1 (attempts 2), and its values."""
    n1 = await _alloc(n1_vlan, status=n1_status)
    rid = await _row(n1, err=OWED_REASONS[reason])
    return n1, rid, _values(await _get(rid))


# --- each writer leaves the owed row on N1 and writes its own row on N2 ---


@pytest.mark.parametrize("reason", list(OWED_REASONS))
async def test_a_successful_join_records_its_own_row_beside_an_owed_removal(reason):
    """Writer 1, the FAILED flip (WIRE-LEDGER-2): a join that lands on N2 for a port
    whose only FAILED row owes a removal from N1 inserts an ACTIVE row on N2, and the
    owed row stays FAILED intended RELEASED on N1 with its attempts and reason."""
    n1, rid, before = await _owed(reason)
    n2 = await _alloc(PREFERRED_VLAN)
    async with TestSessionLocal() as s:
        joined = await record_l2_membership_active(s, RES_ID, n2, SW, PORT)
    assert _values(await _get(rid)) == before
    rows = await _live_rows()
    assert set(rows) == {n1, n2}
    assert joined.id == rows[n2].id != rid
    assert (rows[n2].status, rows[n2].intended) == ("ACTIVE", "ACTIVE")


async def test_a_successful_join_still_flips_a_pending_join_and_a_row_of_its_own_allocation():
    """The flip is unchanged where it owes nothing: a FAILED intended-ACTIVE row on
    another allocation is moved onto N2 and flipped, and a failed leave on N2 itself is
    flipped in place (the port is wanted in N2 again)."""
    n1 = await _alloc(OLD_VLAN, status="RELEASED")
    n2 = await _alloc(PREFERRED_VLAN)
    pending = await _row(n1, intended="ACTIVE", err=JOIN_LOST_ALLOCATION_RELEASED)
    async with TestSessionLocal() as s:
        await record_l2_membership_active(s, RES_ID, n2, SW, PORT)
    row = await _get(pending)
    assert (row.status, row.vlan_assignment_id) == ("ACTIVE", n2)
    assert set(await _live_rows()) == {n2}

    async with TestSessionLocal() as s:
        await s.delete(await s.get(L2PortAssignment, pending))
        await s.commit()
    leave = await _row(n2, err=OWED_REASONS["plain_leave"])
    async with TestSessionLocal() as s:
        await record_l2_membership_active(s, RES_ID, n2, SW, PORT)
    assert (await _get(leave)).status == "ACTIVE"
    assert set(await _live_rows()) == {n2}


@pytest.mark.parametrize("reason", list(OWED_REASONS))
async def test_a_frozen_join_parks_its_own_row_beside_an_owed_removal(reason):
    """Writer 2, the frozen park (WIRE-LEDGER-4): a join on N2 recorded after the freeze
    parks a fresh FROZEN_JOIN_PENDING_REMOVAL row on N2, leaves the row owing the removal
    from N1 as it is, and undoes nothing (the N2 add is tracked by its own row)."""
    n1, rid, before = await _owed(reason)
    n2 = await _alloc(PREFERRED_VLAN)
    await _state(frozen=True)
    undo = AsyncMock(return_value=True)
    async with TestSessionLocal() as s:
        parked = await record_l2_membership_active(s, RES_ID, n2, SW, PORT, undo_lost_join=undo)
    assert _values(await _get(rid)) == before
    rows = await _live_rows()
    assert set(rows) == {n1, n2}
    assert parked.id == rows[n2].id
    assert (rows[n2].status, rows[n2].intended, rows[n2].last_error) == (
        "FAILED",
        "RELEASED",
        FROZEN_JOIN_PENDING_REMOVAL,
    )
    undo.assert_not_awaited()


@pytest.mark.parametrize("undone", [False, True])
@pytest.mark.parametrize("reason", ["plain_leave", "frozen_join", "owed_undo"])
async def test_a_lost_join_records_its_own_row_beside_an_owed_removal(reason, undone):
    """Writer 3, the owed write by key (WIRE-LEDGER-8's reconcile form): a join on N2
    that lost to N2's release, its undo answering False (the removal of N2 owed) or
    True (a pending re-join), records that on a fresh row on N2 and leaves the row
    owing the removal from N1 as it is."""
    n1, rid, before = await _owed(reason)
    n2 = await _alloc(PREFERRED_VLAN, status="RELEASED")
    async with TestSessionLocal() as s:
        await record_l2_membership_active(
            s, RES_ID, n2, SW, PORT, undo_lost_join=AsyncMock(return_value=undone)
        )
    assert _values(await _get(rid)) == before
    rows = await _live_rows()
    assert set(rows) == {n1, n2}
    expected = (
        ("ACTIVE", JOIN_LOST_ALLOCATION_RELEASED)
        if undone
        else ("RELEASED", JOIN_UNDO_PENDING_REMOVAL)
    )
    assert (rows[n2].status, rows[n2].intended, rows[n2].last_error) == ("FAILED", *expected)


@pytest.mark.parametrize("frozen", [False, True])
@pytest.mark.parametrize("intended", ["ACTIVE", "RELEASED"])
@pytest.mark.parametrize("reason", list(OWED_REASONS))
async def test_a_failure_written_by_key_records_its_own_row_beside_an_owed_removal(
    reason, intended, frozen
):
    """Writer 4, a failure written by key (a failed create_vlan, driver load, login, or
    add on the reconcile, and a failed removal): the failure on N2 is recorded on a
    fresh row on N2, in either direction; the row owing the removal from N1 keeps its
    allocation, attempts, and reason. On a frozen reservation a build failure is a
    pending release of N2 (WIRE-LEDGER-17), still on its own row."""
    n1, rid, before = await _owed(reason)
    n2 = await _alloc(PREFERRED_VLAN)
    if frozen:
        await _state(frozen=True)
    async with TestSessionLocal() as s:
        written = await record_l2_failed(
            s, RES_ID, n2, SW, PORT, 3, "create_vlan failed: down", intended=intended
        )
    assert _values(await _get(rid)) == before
    rows = await _live_rows()
    assert set(rows) == {n1, n2}
    assert written.id == rows[n2].id
    want = "RELEASED" if frozen or intended == "RELEASED" else "ACTIVE"
    assert (rows[n2].status, rows[n2].intended) == ("FAILED", want)


async def test_a_build_failure_with_no_allocation_never_takes_an_owed_removal():
    """A build failure that names no allocation (the reconcile's unresolved fabric)
    keeps the prior allocation of the row it takes, so it must not take the row owing
    the removal from N1: it records a nil-allocation row of its own."""
    n1, rid, before = await _owed()
    async with TestSessionLocal() as s:
        await record_l2_failed(s, RES_ID, None, SW, PORT, 0, "boom", intended="ACTIVE")
    assert _values(await _get(rid)) == before
    assert set(await _live_rows()) == {n1, uuid.UUID(int=0)}


async def test_a_failure_by_key_still_writes_on_the_rows_it_may_take():
    """Unchanged where nothing is owed: a failure on N2 writes on the port's row on N2,
    and a build failure moves a pending join of another allocation onto N2."""
    n1 = await _alloc(OLD_VLAN, status="RELEASED")
    n2 = await _alloc(PREFERRED_VLAN)
    pending = await _row(n1, intended="ACTIVE", err="boom")
    async with TestSessionLocal() as s:
        await record_l2_failed(s, RES_ID, n2, SW, PORT, 1, "again", intended="ACTIVE")
    assert (await _get(pending)).vlan_assignment_id == n2
    assert set(await _live_rows()) == {n2}


@pytest.mark.parametrize("writer", ["owed_write", "leave_failure"])
async def test_a_release_failure_by_key_never_takes_an_active_row_of_another_allocation(writer):
    """The reverse order: the port's only row is ACTIVE on N2 (another pass recorded it
    while this pass's join on N1 was in flight), and a release-direction failure names
    N1: a lost join's owed write (its undo failed) or a failed removal written by key.
    The write records its own row on N1, FAILED intended RELEASED, and the ACTIVE row on
    N2 keeps its status, allocation, and attempts. Before, the write moved the ACTIVE
    row onto N1, and no row named N2."""
    n2 = await _alloc(PREFERRED_VLAN)
    active = await _row(n2, status="ACTIVE", intended="ACTIVE", attempts=0)
    before = _values(await _get(active))
    n1 = await _alloc(OLD_VLAN, status="RELEASED" if writer == "owed_write" else "ACTIVE")
    async with TestSessionLocal() as s:
        if writer == "owed_write":
            written = await record_l2_membership_active(
                s, RES_ID, n1, SW, PORT, undo_lost_join=AsyncMock(return_value=False)
            )
        else:
            written = await record_l2_failed(
                s, RES_ID, n1, SW, PORT, 3, "remove_from_vlan failed: boom", intended="RELEASED"
            )
    assert _values(await _get(active)) == before
    rows = await _live_rows()
    assert set(rows) == {n1, n2}
    assert written.id == rows[n1].id != active
    reason = (
        JOIN_UNDO_PENDING_REMOVAL if writer == "owed_write" else "remove_from_vlan failed: boom"
    )
    assert (rows[n1].status, rows[n1].intended, rows[n1].last_error) == (
        "FAILED",
        "RELEASED",
        reason,
    )


@pytest.mark.parametrize("beside", ["nothing", "active_on_n2"])
async def test_a_release_failure_by_key_still_writes_its_own_row_and_a_pending_join(beside):
    """Unchanged where the release failure names its own row's allocation, the ordinary
    failed leave: the port's ACTIVE row on N1 is written FAILED intended RELEASED in
    place (an ACTIVE row on N2 beside it, a two-writer race, keeps its values). And a
    lost join's owed write still takes the port's pending join of another allocation,
    the join's own row, onto N1."""
    n1 = await _alloc(OLD_VLAN)
    n2 = await _alloc(PREFERRED_VLAN)
    leave = await _row(n1, status="ACTIVE", intended="ACTIVE", attempts=0)
    other = None
    if beside == "active_on_n2":
        other = await _row(n2, status="ACTIVE", intended="ACTIVE", attempts=0)
        other_before = _values(await _get(other))
    async with TestSessionLocal() as s:
        written = await record_l2_failed(
            s, RES_ID, n1, SW, PORT, 3, "remove_from_vlan failed: boom", intended="RELEASED"
        )
    assert written.id == leave
    row = await _get(leave)
    assert (row.status, row.intended, row.vlan_assignment_id, row.attempts) == (
        "FAILED",
        "RELEASED",
        n1,
        3,
    )
    if other is not None:
        assert _values(await _get(other)) == other_before
    assert set(await _live_rows()) == ({n1, n2} if other else {n1})

    n0 = await _alloc(OTHER_VLAN, status="RELEASED")
    n3 = await _alloc(OTHER_VLAN + 1, status="RELEASED")
    async with TestSessionLocal() as s:
        for rid in [leave] + ([other] if other else []):
            await s.delete(await s.get(L2PortAssignment, rid))
        await s.commit()
    pending = await _row(n0, intended="ACTIVE", err=JOIN_LOST_ALLOCATION_RELEASED)
    async with TestSessionLocal() as s:
        await record_l2_membership_active(
            s, RES_ID, n3, SW, PORT, undo_lost_join=AsyncMock(return_value=False)
        )
    row = await _get(pending)
    assert (row.status, row.intended, row.vlan_assignment_id, row.last_error) == (
        "FAILED",
        "RELEASED",
        n3,
        JOIN_UNDO_PENDING_REMOVAL,
    )
    assert set(await _live_rows()) == {n3}


# --- a lost join's undo that succeeds beside a tracked join (issue #2132) ---


@pytest.mark.parametrize("sibling", ["ACTIVE", "pending_join"])
async def test_an_owed_undo_beside_a_tracked_join_is_released_not_turned_into_a_join(sibling):
    """A row owing a lost join's undo whose port already holds another join of the
    reservation (an ACTIVE row, or a pending join) is not turned into a second pending
    join of the port when its removal succeeds: settle_undone_join refuses it."""
    n1 = await _alloc(OLD_VLAN, status="RELEASED")
    n2 = await _alloc(PREFERRED_VLAN)
    rid = await _row(n1, err=JOIN_UNDO_PENDING_REMOVAL)
    if sibling == "ACTIVE":
        await _row(n2, status="ACTIVE", intended="ACTIVE", attempts=0)
    else:
        await _row(n2, intended="ACTIVE", err="boom")
    async with TestSessionLocal() as s:
        settled = await settle_undone_join(s, RES_ID, SW, PORT, vlan_assignment_id=n1)
    assert settled is False
    assert (await _get(rid)).last_error == JOIN_UNDO_PENDING_REMOVAL


async def test_an_owed_undo_alone_still_becomes_a_pending_join():
    n1 = await _alloc(OLD_VLAN, status="RELEASED")
    rid = await _row(n1, err=JOIN_UNDO_PENDING_REMOVAL)
    async with TestSessionLocal() as s:
        assert await settle_undone_join(s, RES_ID, SW, PORT, vlan_assignment_id=n1) is True
    row = await _get(rid)
    assert (row.intended, row.last_error) == ("ACTIVE", JOIN_LOST_ALLOCATION_RELEASED)


# --- the supersession rule meets the two-row layout ---


@pytest.mark.parametrize("reason", ["plain_leave", "stale_build", "frozen_join", "owed_undo"])
async def test_an_owed_removal_of_a_number_the_port_holds_live_is_settled_on_its_own_row(reason):
    """The removal of N1's number is not driven when the port holds that number live
    through this reservation's ACTIVE row on N2 (N2 took N1's number): the owed row is
    released with no driver call, and the ACTIVE row on N2 is untouched (before, a
    landed add's settlement released the port's first live row, the ACTIVE one)."""
    n1, rid, _ = await _owed(reason, n1_vlan=PREFERRED_VLAN)
    n2 = await _alloc(PREFERRED_VLAN)
    active = await _row(n2, status="ACTIVE", intended="ACTIVE", attempts=0)
    async with TestSessionLocal() as s:
        settled = await supersede_l2_release_if_reclaimed(s, await _get(rid))
    assert settled is True
    assert (await _get(rid)).status == "RELEASED"
    assert (await _get(active)).status == "ACTIVE"


@pytest.mark.parametrize("reason", ["plain_leave", "owed_undo"])
async def test_an_owed_removal_beside_a_join_in_another_number_is_driven(reason):
    n1, rid, before = await _owed(reason)
    n2 = await _alloc(PREFERRED_VLAN)
    await _row(n2, status="ACTIVE", intended="ACTIVE", attempts=0)
    async with TestSessionLocal() as s:
        assert await supersede_l2_release_if_reclaimed(s, await _get(rid)) is False
    assert _values(await _get(rid)) == before


@pytest.mark.parametrize("pending_join_older", [True, False])
async def test_the_remove_gate_judges_the_row_on_the_removal_s_allocation(pending_join_older):
    """The remove gate (`membership_needs_remove`) given N1 judges the port's row on N1
    (the owed removal: a removal belongs), whatever the key order says of the pending
    join on N2 beside it; given N2 it judges the pending join (nothing to remove), and
    given an allocation the port has no row on it judges the key's first row."""
    from datetime import datetime, timedelta, timezone

    from app.services.l2_membership_service import membership_needs_remove

    n1, rid, _ = await _owed()
    n2 = await _alloc(PREFERRED_VLAN)
    join = await _row(n2, intended="ACTIVE", err="boom")
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    async with TestSessionLocal() as s:
        older, newer = (join, rid) if pending_join_older else (rid, join)
        (await s.get(L2PortAssignment, older)).created_at = base
        (await s.get(L2PortAssignment, newer)).created_at = base + timedelta(seconds=1)
        await s.commit()
    async with TestSessionLocal() as s:
        assert await membership_needs_remove(s, RES_ID, SW, PORT, n1) is True
        assert await membership_needs_remove(s, RES_ID, SW, PORT, n2) is False
        first_is_owed = not pending_join_older
        assert await membership_needs_remove(s, RES_ID, SW, PORT, uuid.uuid4()) is first_is_owed


# --- the retry channels and the teardown finish the owed removal ---


async def _seed_two_rows(*, same_number, owed_reason="plain_leave"):
    """The issue's end state: the owed removal on N1 and an ACTIVE join on N2."""
    n1, rid, _ = await _owed(owed_reason, n1_vlan=PREFERRED_VLAN if same_number else OLD_VLAN)
    n2 = await _alloc(PREFERRED_VLAN)
    active = await _row(n2, status="ACTIVE", intended="ACTIVE", attempts=0)
    return n1, rid, n2, active


@pytest.mark.parametrize("channel", ["tick", "manual"])
@pytest.mark.parametrize("same_number", [False, True])
async def test_the_retry_finishes_the_owed_removal_and_leaves_the_join(channel, same_number):
    """The retry selects the row on N1 and removes N1's number from the port (or, when
    N2 holds that same number live, settles the row with no driver call); the ACTIVE
    row on N2 is untouched either way."""
    from app.services.wiring_retry_service import reattempt_reservation, run_wiring_retry_tick

    n1, rid, n2, active = await _seed_two_rows(same_number=same_number)
    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        if channel == "tick":
            await run_wiring_retry_tick(_db_session_factory(), reader=up.reader)
        else:
            result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    owed = await _get(rid)
    assert (owed.status, owed.vlan_assignment_id) == ("RELEASED", n1)
    assert (await _get(active)).status == "ACTIVE"
    if same_number:
        assert _ops(calls) == []
    else:
        assert _ops(calls) == [("remove_from_vlan", PORT, OLD_VLAN)]
    if channel == "manual":
        (outcome,) = result["results"]
        assert outcome["id"] == str(rid)
        assert outcome["outcome"] == ("superseded" if same_number else "released")


@pytest.mark.parametrize("same_number", [False, True])
async def test_the_teardown_removes_the_join_and_the_tick_then_finishes_the_owed_removal(
    same_number,
):
    """The terminal teardown removes the ACTIVE row on N2 and leaves the row owing the
    removal from N1 as it is, release-direction work it leaves to the retry channels on
    every layer (WIRE-TEARDOWN-6); the tick, which drives release rows on a frozen
    reservation, then removes N1's number and releases that row. Neither pass releases
    the other's row."""
    from app.services.nats_consumer import _teardown_from_ledgers
    from app.services.wiring_retry_service import run_wiring_retry_tick

    n1, rid, n2, active = await _seed_two_rows(same_number=same_number)
    before = _values(await _get(rid))
    await _state(frozen=True)
    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        await _teardown_from_ledgers(RES_ID, up.reader.fresh(), _db_session_factory())
    assert _ops(calls) == [("remove_from_vlan", PORT, PREFERRED_VLAN)]
    assert (await _get(active)).status == "RELEASED"
    assert _values(await _get(rid)) == before

    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        await run_wiring_retry_tick(_db_session_factory(), reader=up.reader)
    removed = PREFERRED_VLAN if same_number else OLD_VLAN
    assert _ops(calls) == [("remove_from_vlan", PORT, removed)]
    owed = await _get(rid)
    assert (owed.status, owed.vlan_assignment_id) == ("RELEASED", n1)


async def test_the_admin_redrive_finishes_a_pinned_owed_removal_beside_the_join():
    """A removal pinned by a broken driver package on N1 beside the join's row on N2:
    the admin re-drive removes N1's number and releases that row only."""
    from app.services.nats_consumer import WIRING_PACKAGE_UNLOADABLE_PREFIX
    from app.services.wiring_retry_service import redrive_pinned_releases

    n1 = await _alloc(OLD_VLAN, status="RELEASED")
    rid = await _row(n1, err=f"{WIRING_PACKAGE_UNLOADABLE_PREFIX}: bad zip")
    n2 = await _alloc(PREFERRED_VLAN)
    active = await _row(n2, status="ACTIVE", intended="ACTIVE", attempts=0)
    await _state(frozen=True)
    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        result = await redrive_pinned_releases(RES_ID, _db_session_factory(), reader=up.reader)
    assert _ops(calls) == [("remove_from_vlan", PORT, OLD_VLAN)]
    assert (await _get(rid)).status == "RELEASED"
    assert (await _get(active)).status == "ACTIVE"
    assert [r["id"] for r in result["results"]] == [str(rid)]


# --- the two passes the issue describes, through the reconcile ---


@pytest.mark.parametrize("second_save", ["switch_up", "switch_down"])
async def test_two_saves_keep_the_allocation_and_the_port_s_row_on_it(second_save):
    """Save 1 drops the port and its removal fails: the row owing the removal from N1
    keeps N1 ACTIVE (WIRE-VLAN-4). Save 2 puts the port back and re-resolves the
    reservation's allocation, which is N1 still (WIRE-VLAN-1), so the port's join names
    the row's own allocation: with the switch up the join lands and records that row
    ACTIVE on N1; with the switch still down its login fails and that row becomes a
    pending join on N1, which a retry with the switch healthy builds. No second row and
    no second allocation either way, and N1's number is never removed from the port."""
    from app.services.nats_consumer import _reconcile_l2_memberships
    from app.services.wiring_retry_service import reattempt_reservation

    n1 = await _alloc(OLD_VLAN)
    first = await _row(n1, status="ACTIVE", intended="ACTIVE", attempts=0)

    execute_fn, _ = _recorder(lambda action, vlan: action == "remove_from_vlan")
    with _patches(execute_fn, fork_wires=[]) as up:
        await _reconcile_l2_memberships(RES_ID, [], up.reader.fresh(), _db_session_factory())
    owed = await _get(first)
    assert (owed.status, owed.intended, owed.vlan_assignment_id) == ("FAILED", "RELEASED", n1)
    async with TestSessionLocal() as s:
        assert (await s.get(VlanAssignment, n1)).status == "ACTIVE"

    down = second_save == "switch_down"
    execute_fn, calls = _recorder(lambda action, vlan: down and action == "login")
    with _patches(execute_fn) as up:
        await _reconcile_l2_memberships(RES_ID, [WIRE], up.reader.fresh(), _db_session_factory())
    rows = await _live_rows()
    assert set(rows) == {n1} and rows[n1].id == first
    assert (rows[n1].status, rows[n1].intended) == (
        ("FAILED", "ACTIVE") if down else ("ACTIVE", "ACTIVE")
    )
    assert _ops(calls) == ([] if down else [("add_to_vlan", PORT, OLD_VLAN)])

    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert _ops(calls) == ([("add_to_vlan", PORT, OLD_VLAN)] if down else [])
    rows = await _live_rows()
    assert set(rows) == {n1} and (rows[n1].id, rows[n1].status) == (first, "ACTIVE")
    async with TestSessionLocal() as s:
        allocations = (await s.execute(select(VlanAssignment))).scalars().all()
    assert [(a.id, a.status) for a in allocations] == [(n1, "ACTIVE")]


# --- the owed-undo deferral is unchanged; a plain failed leave defers nothing ---


@pytest.mark.parametrize("reason", ["plain_leave", "owed_undo"])
async def test_only_an_owed_undo_defers_the_port_s_join(reason):
    """Through the shared apply: a port whose row owes a lost join's undo gets no add
    (l2_join_deferred_for_owed_undo, #1413); a port whose row owes a plain removal is
    joined on N2, and its owed row stays on N1."""
    from app.services.nats_consumer import _apply_l2_memberships

    n1, rid, before = await _owed(reason)
    n2 = await _alloc(PREFERRED_VLAN)
    add = {
        "switch_device_id": SW,
        "port": PORT,
        "vlan_assignment_id": n2,
        "vlan_id": PREFERRED_VLAN,
    }
    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        await _apply_l2_memberships(RES_ID, [], [add], up.reader.fresh(), _db_session_factory())
    assert _values(await _get(rid)) == before
    if reason == "owed_undo":
        assert _ops(calls) == []
        assert set(await _live_rows()) == {n1}
    else:
        assert _ops(calls) == [("add_to_vlan", PORT, PREFERRED_VLAN)]
        assert (await _live_rows())[n2].status == "ACTIVE"


# --- issue #2125: each retry op names its own row ---


async def _two_due_rows(kind):
    """Two due rows of one port on two allocations: `removal_and_build` is the #2132
    layout (a removal owed on N1, a pending join on N2); `two_builds` is the race of
    the issue (two pending joins)."""
    n1 = await _alloc(OLD_VLAN)
    n2 = await _alloc(PREFERRED_VLAN)
    first_intended = "RELEASED" if kind == "removal_and_build" else "ACTIVE"
    x = await _row(n1, intended=first_intended, attempts=1, err="x-failed")
    y = await _row(n2, intended="ACTIVE", attempts=1, err="y-failed")
    return x, y


async def _rows_in_order(ids):
    async with TestSessionLocal() as s:
        loaded = {
            r.id: r
            for r in (
                await s.execute(select(L2PortAssignment).where(L2PortAssignment.id.in_(ids)))
            ).scalars()
        }
    return [loaded[i] for i in ids]


@pytest.mark.parametrize("order", ["x_first", "y_first"])
@pytest.mark.parametrize("failing", [OLD_VLAN, PREFERRED_VLAN], ids=["n1_op_fails", "n2_op_fails"])
async def test_a_retry_failure_lands_on_the_row_of_its_own_allocation(failing, order):
    """A removal owed on N1 and a pending join on N2, both due in one pass, in either
    load order: the op that fails records its failure (attempts, reason, direction) on
    the row of its own allocation, and the other op's success settles its own row."""
    from app.services.wiring_claim import WiringRowClaims
    from app.services.wiring_retry_service import _reattempt_l2_rows

    x, y = await _two_due_rows("removal_and_build")
    rows = await _rows_in_order([x, y] if order == "x_first" else [y, x])
    execute_fn, _calls = _recorder(lambda action, vlan: vlan == failing)
    with _patches(execute_fn) as up:
        outcomes = await _reattempt_l2_rows(
            rows, _db_session_factory(), WiringRowClaims(), ctx=up.reader.fresh()
        )
    rx, ry = await _get(x), await _get(y)
    by_id = {o["id"]: o["outcome"] for o in outcomes}
    if failing == OLD_VLAN:
        assert _values(rx)[:4] == ("FAILED", "RELEASED", rx.vlan_assignment_id, 4)
        assert rx.last_error == "boom"
        assert (ry.status, ry.intended, ry.attempts) == ("ACTIVE", "ACTIVE", 1)
        assert by_id == {str(x): "still_failed", str(y): "reconnected"}
    else:
        assert rx.status == "RELEASED"
        assert (ry.status, ry.intended, ry.attempts, ry.last_error) == (
            "FAILED",
            "ACTIVE",
            4,
            "boom",
        )
        assert by_id == {str(x): "released", str(y): "still_failed"}


@pytest.mark.parametrize("order", ["x_first", "y_first"])
async def test_a_retry_failure_of_one_of_two_joins_lands_on_its_own_row(order):
    """The issue's staged sequence: two pending joins of one port on two allocations,
    the add on N2 failing. Its failure is written on the N2 row and never on the N1
    row. Loaded N2 first, the failing add runs first and records on its own row; loaded
    N1 first, the N1 add lands first and the N2 add is then skipped (the port is
    joined, `is_membership_active`), so the N2 row, which no pass would drive any more,
    owes the removal from its own number instead (issue #2176, WIRE-L2-8)."""
    from app.services.l2_membership_service import LANDED_JOIN_PENDING_REMOVAL
    from app.services.wiring_claim import WiringRowClaims
    from app.services.wiring_retry_service import _reattempt_l2_rows

    x, y = await _two_due_rows("two_builds")
    rows = await _rows_in_order([x, y] if order == "x_first" else [y, x])
    execute_fn, _calls = _recorder(lambda action, vlan: vlan == PREFERRED_VLAN)
    with _patches(execute_fn) as up:
        await _reattempt_l2_rows(
            rows, _db_session_factory(), WiringRowClaims(), ctx=up.reader.fresh()
        )
    rx, ry = await _get(x), await _get(y)
    assert (rx.status, rx.attempts, rx.last_error) == ("ACTIVE", 1, None)
    if order == "y_first":
        assert (ry.status, ry.intended, ry.attempts, ry.last_error) == (
            "FAILED",
            "ACTIVE",
            4,
            "boom",
        )
    else:
        assert (ry.status, ry.intended, ry.attempts, ry.last_error) == (
            "FAILED",
            "RELEASED",
            0,
            LANDED_JOIN_PENDING_REMOVAL,
        )


@pytest.mark.parametrize("order", ["x_first", "y_first"])
async def test_the_manual_retry_route_reports_each_row_of_one_port(order, monkeypatch):
    """Through the manual retry route (WIRE-RETRY-1): with the removal on N1 failing
    and the join on N2 landing, the response names the N1 row still_failed and the N2
    row reconnected, each with its own allocation."""
    import functools
    from datetime import datetime, timedelta, timezone

    from app.main import app
    from app.routers import executions as ex_router
    from app.services.wiring_retry_service import reattempt_reservation
    from httpx import ASGITransport, AsyncClient

    x, y = await _two_due_rows("removal_and_build")
    # The manual retry loads the reservation's FAILED rows oldest first.
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    first, second = (x, y) if order == "x_first" else (y, x)
    async with TestSessionLocal() as s:
        (await s.get(L2PortAssignment, first)).created_at = base
        (await s.get(L2PortAssignment, second)).created_at = base + timedelta(seconds=1)
        await s.commit()
    execute_fn, _calls = _recorder(lambda action, vlan: vlan == OLD_VLAN)
    with _patches(execute_fn) as up:
        monkeypatch.setattr(ex_router, "make_session_ctx_factory", _db_session_factory)
        monkeypatch.setattr(
            ex_router,
            "reattempt_reservation",
            functools.partial(reattempt_reservation, reader=up.reader),
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            resp = await c.post(
                f"/internal/reservations/{RES_ID}/wiring/retry",
                headers={"X-Internal-Token": "test-token"},
            )
    assert resp.status_code == 200
    by_id = {r["id"]: r for r in resp.json()["results"]}
    rx, ry = await _get(x), await _get(y)
    assert by_id[str(x)]["outcome"] == "still_failed"
    assert by_id[str(x)]["vlan_assignment_id"] == str(rx.vlan_assignment_id)
    assert by_id[str(x)]["attempts"] == 4
    assert by_id[str(y)]["outcome"] == "reconnected"
    assert by_id[str(y)]["vlan_assignment_id"] == str(ry.vlan_assignment_id)
    assert (rx.intended, ry.status) == ("RELEASED", "ACTIVE")


# --- the wiring status lists both rows of one port ---


async def test_the_wiring_status_lists_the_owed_removal_and_the_join_of_one_port(monkeypatch):
    """The status route answers one entry per row, so a port holding the owed removal
    on N1 and the join on N2 shows both, each with its own allocation, VLAN number,
    status, and direction."""
    from app.database import get_db
    from app.main import app
    from httpx import ASGITransport, AsyncClient

    n1, rid, n2, active = await _seed_two_rows(same_number=False)

    async def _db():
        async with TestSessionLocal() as s:
            yield s

    app.dependency_overrides[get_db] = _db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            resp = await c.get(
                f"/internal/reservations/{RES_ID}/wiring-status",
                headers={"X-Internal-Token": "test-token"},
            )
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200
    l2 = {c["id"]: c for c in resp.json()["connections"] if c["layer"] == "l2"}
    assert set(l2) == {str(rid), str(active)}
    owed, joined = l2[str(rid)], l2[str(active)]
    assert (owed["port"], owed["vlan"], owed["status"], owed["intended"]) == (
        PORT,
        OLD_VLAN,
        "FAILED",
        "RELEASED",
    )
    assert owed["vlan_assignment_id"] == str(n1)
    assert (joined["port"], joined["vlan"], joined["status"], joined["intended"]) == (
        PORT,
        PREFERRED_VLAN,
        "ACTIVE",
        "ACTIVE",
    )
    assert joined["vlan_assignment_id"] == str(n2)
