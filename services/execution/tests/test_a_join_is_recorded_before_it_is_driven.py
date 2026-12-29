"""A join is recorded before it is driven, and one function decides when a VLAN number is
released (WIRE-L2-9, WIRE-VLAN-4).

The invariant, asked after every step of every history (`_started_join_stage.JoinStage`):
the number of every VLAN a port of the reservation is in is held by an ACTIVE allocation of
the reservation, and no `delete_vlan` was driven for it. The other direction, at the end of
every history: the ports are out of their VLANs and every allocation is RELEASED.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.services import nats_consumer
from app.services.l1_assignment_service import get_wiring_state
from app.services.l2_membership_service import LANDED_JOIN_PENDING_REMOVAL
from app.services.wiring_retry_service import WiringReservationFrozen
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._held_allocation_stage import P1, P2
from tests._join_histories import HistoryStage
from tests._started_join_stage import (
    FAULTS,
    JOINS,
    PASSES,
    JoinStage,
    interrupted_join_then_a_release,
)

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
Sessions = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def stage():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield JoinStage(Sessions)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.mark.parametrize("name", PASSES)
@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("join", JOINS)
async def test_a_number_is_held_until_its_last_port_is_out(stage, join, fault, name):
    await interrupted_join_then_a_release(stage, join, fault, name)
    assert stage.broken_rule == []
    assert stage.members == set()
    # The row with a pinned reason, which the refused start left as it was, is driven by no
    # channel and keeps the allocation it names (WIRE-VLAN-4) until an admin acts.
    kept = (join, fault) == ("save_beside_a_pinned_row", "start_refused")
    assert await stage.active_numbers() == ([401] if kept else [])


@pytest.mark.parametrize("seed", range(60))
async def test_random_histories_keep_every_number_a_port_is_in_and_no_other(stage, seed):
    history = HistoryStage(Sessions)
    await history.run(seed)
    assert history.broken_rule == [], "\n".join(history.log)
    assert await history.left() == (0, 0, 0), "\n".join(history.log)


# --- another pass while the add is on the wire ---


@pytest.mark.parametrize("ends", ["lands", "fails", "dies"])
@pytest.mark.parametrize("other", ["the_teardown", "a_save_without_the_port", "a_tick", "a_retry"])
@pytest.mark.parametrize("join", ["first_join", "retry_from_no_allocation"])
async def test_a_started_join_is_its_holder_s_while_the_add_is_on_the_wire(
    stage, join, other, ends
):
    """The other pass drives nothing for the port and releases nothing of it. The teardown
    alone writes on the row: it owes the removal from then on, its claim kept."""
    call = await JOINS[join](stage)
    before, after = [], []

    async def _row():
        ((status, intended, va),) = await stage.rows_of(P1)
        async with Sessions() as s:
            row = await s.scalar(
                select(L2PortAssignment).where(
                    L2PortAssignment.port == P1, L2PortAssignment.status == "FAILED"
                )
            )
        return status, intended, va, row.claimed_until

    async def _other_pass():
        before.append(await _row())
        if other == "the_teardown":
            await stage.end()
            await stage.teardown()
        elif other == "a_save_without_the_port":
            await stage.save(P2)
        elif other == "a_tick":
            await stage.tick(P1, P2)
        else:
            try:
                await stage.manual_retry(P1, P2)
            except WiringReservationFrozen:
                pass
        driven = [c for c in stage._calls if c[1] == P1 or c[0] == "delete_vlan"]
        after.append((await _row(), driven, await stage.n1_status()))

    real, done = nats_consumer._run_driver_with_retry, []

    async def _call(driver_path, action, context, passwords, method_kwargs=None, **kwargs):
        if action == "add_to_vlan" and not done:
            done.append(True)
            await _other_pass()
        return await real(driver_path, action, context, passwords, method_kwargs, **kwargs)

    if ends == "fails":
        stage.refuse = {(stage.s1, "add_to_vlan")}
    stage.fault = "process_ended" if ends == "dies" else None
    with patch.object(nats_consumer, "_run_driver_with_retry", new=_call):
        await stage.step("the join", call)

    (started,), ((now, driven, n1),) = before, after
    assert started[:3] == ("FAILED", "ACTIVE", stage.n1) and started[3] is not None
    assert now == (("FAILED", "RELEASED", *started[2:]) if other == "the_teardown" else started)
    assert (driven, n1) == ([], "ACTIVE")

    if other != "the_teardown":
        await stage.step("a save without the ports", stage.save())
    await stage.drain()
    assert stage.broken_rule == []
    assert stage.members == set()
    assert await stage.active_numbers() == []


async def test_a_save_that_met_a_started_join_of_a_port_it_drops_is_not_done(stage):
    """Through the consumer: the event is not stamped and is delivered again
    (`WiringPairHeld`), and once the join is recorded the save removes the port."""
    await stage.seed_n1()
    row = await stage.seed_row(
        P1, status="FAILED", claimed_until=datetime.now(timezone.utc) + timedelta(minutes=5)
    )
    stage.members.add((stage.s1, P1, stage.vlan))
    event = {"reservation_id": stage.a, "fork_version": 2, "event": "reservation.wiring_changed"}

    async def _applied(reader):
        return await nats_consumer.handle_wiring_changed(event, stage.factory(), reader=reader)

    with pytest.raises(nats_consumer.WiringPairHeld):
        await stage._run(stage.wires(), _applied)
    async with Sessions() as s:
        state = await get_wiring_state(s, stage.a)
    assert state is None or state.last_applied_fork_version is None
    assert (await stage.row(row))[:2] == ("FAILED", "ACTIVE")

    await stage.end_claims()
    assert await stage._run(stage.wires(), _applied) == [
        ("remove_from_vlan", P1, stage.vlan),
        ("delete_vlan", None, stage.vlan),
    ]
    async with Sessions() as s:
        assert (await get_wiring_state(s, stage.a)).last_applied_fork_version == 2


@pytest.mark.parametrize("one_access_vlan", [False, True], ids=["several_numbers", "one_number"])
async def test_an_owed_removal_is_driven_beside_the_port_s_next_reservation(stage, one_access_vlan):
    """A ends with its removal refused, and E joins the port in a VLAN of its own. The retry
    then drives A's removal, from A's number alone (WIRE-LEDGER-16): E's membership stands on
    both models of a switch, A's number is freed, and E's end leaves nothing."""
    history = HistoryStage(Sessions)
    history.one_access_vlan = one_access_vlan
    history.wired[history.a] = (P1,)
    await history.step("A joins", history._save(history.a))
    ((_switch, _port, old),) = history.members
    history.refuse = {(history.s1, "remove_from_vlan")}
    await history._end(history.a)
    history.refuse = set()
    history.wired[history.e] = (P1,)
    await history.step("E joins", history._save(history.e))
    (new,) = {vlan for _s, _p, vlan in history.members} - {old}
    history._calls = []
    await history.step("tick", history._tick())
    assert history._calls == [("remove_from_vlan", P1, old), ("delete_vlan", None, old)]
    assert history.members == {(history.s1, P1, new)}
    assert await history.left() == (1, 1, 1)
    await history._end(history.e)
    assert history.broken_rule == []
    assert await history.left() == (0, 0, 0)


async def test_a_row_a_tick_released_since_the_teardown_read_it_is_not_parked(stage):
    """The tick removes a port whose removal is owed between the teardown's read of the row
    and the row's own step: the step answers that nothing is left to remove."""
    await stage.seed_n1()
    await stage.seed_row(
        P1, status="FAILED", intended="RELEASED", last_error=LANDED_JOIN_PENDING_REMOVAL
    )
    stage.members.add((stage.s1, P1, stage.vlan))
    await stage.end()
    real, answers = nats_consumer._park_l2_for_teardown, []

    async def _after_a_tick(*args):
        await stage.tick()
        answers.append(await real(*args))
        return answers[-1]

    with patch.object(nats_consumer, "_park_l2_for_teardown", new=_after_a_tick):
        await stage.step("teardown", stage.teardown())
    assert answers == [False]
    assert stage.members == set() and stage.broken_rule == []
