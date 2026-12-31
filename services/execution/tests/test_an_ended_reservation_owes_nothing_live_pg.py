"""Postgres-live proof that what an ended reservation owes nothing for is settled once, beside
any other pass (WIRE-RETRY-33, WIRE-VLAN-4; issues #2563 and #2527).

The cuts of _ended_stage.py on PostgreSQL 16, and the tick's own check beside a second actor,
in both orders with the first SEEN at the step, and at the same moment over many rounds
(`ENDED_RACE_ROUNDS`, 40 here):

- a second tick, as of another process; the reservation's teardown; an admin's settle: the
  allocation is released once, and each switch HERD created its VLAN on is asked once;
- the end of a live reservation with a pending join, beside a retry that numbers the join:
  at most two ticks later no allocation of the reservation is ACTIVE and no port is joined;
- a fork save held at each of `STEPS` while its reservation is frozen, ticked, and torn down
  (_save_at_the_end_stage.py): no number is released under a port, and nothing is left;
- a save cut off before each of its statements, commits, and driver calls: a hop's row is
  settled only where no call named its key, and there always (_unpaired_hops_stage.py);
- a row another transaction has locked is passed over and never waited for.

Used ledger (issue #819): every test runs in a scratch schema of its own, built from the models
and dropped after, that holds other reservations' rows on every layer and their allocations,
asserted unchanged after every test.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import os
import random
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.schemas.wiring_settle import WiringRowSettleRequest
from app.services import execution_service, l1_assignment_service, owes_nothing, vlan_service
from app.services.nats_consumer import (
    WIRING_PASS_LOCK_PREFIX,
    WIRING_UNRESOLVABLE_REASON,
    _teardown_from_ledgers,
)
from app.services.wiring_retry_service import run_wiring_retry_tick
from app.services.wiring_settle import (
    SettleRefused,
    is_settled_by_hand,
    settle_token,
    settle_wiring_row,
)
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests import _l1_line as l1
from tests._ended_stage import CUTS, LONG_AGO, NIL, EndedStage
from tests._held_allocation_stage import P1
from tests._save_at_the_end_stage import ORDERS, STEPS, SaveAtTheEndStage, a_save_beside_the_end
from tests._settle_stage import REASON
from tests._unpaired_hops_stage import (
    BEFORE_THE_CONNECT,
    CUT_SCENES,
    PAIR,
    SAME_KEY,
    SAME_KEY_TAGGED,
    WITH_NO_LIVE_ROW,
    CutLines,
    a_connect_whose_save_outlives_its_reservation,
    a_pair_with_no_live_row_when_its_reservation_ends,
    a_save_cut_at_every_step,
    a_save_that_lost_its_slot,
    a_save_that_outlives_its_reservation,
)

_PG = pg_live_target()
PG_DSN = _PG.dsn
ROUNDS = int(os.environ.get("ENDED_RACE_ROUNDS", "40"))

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def stage():
    async with scratch_schema(PG_DSN, Base.metadata, "ended_owes_nothing") as schema:
        engine = create_async_engine(
            PG_DSN,
            connect_args={"server_settings": {"search_path": schema, "lock_timeout": "15s"}},
        )
        try:
            await assert_connected_schema(engine, schema)
            live = EndedStage(async_sessionmaker(engine, expire_on_commit=False))
            # A live reservation: a row on every layer, an allocation with no row among them.
            await live.seed_foreign()
            yield live
            assert len(live.foreign_before) == 5
            assert await live.foreign() == live.foreign_before
        finally:
            await engine.dispose()


@pytest.mark.parametrize("cut", CUTS)
async def test_one_tick_releases_what_a_pass_was_cut_off_before_releasing(stage, cut):
    await CUTS[cut](stage)
    assert await stage.n1_status() == "ACTIVE"
    await stage.tick()
    assert await stage.stored(stage.n1) == ("RELEASED", [])
    assert stage.stats["ended_allocations"] == 1
    if cut != "join":
        await stage.check(held=False)


# --- the second actor ---


async def _left_behind(stage) -> uuid.UUID:
    """A new ended reservation whose last row was settled and whose allocation was not."""
    stage.a = str(uuid.uuid4())
    await stage.seed_n1()
    await stage.end()
    return stage.n1


async def _with_an_owed_row(stage) -> uuid.UUID:
    va = await _left_behind(stage)
    await stage.seed_row(P1, status="FAILED", intended="RELEASED", last_error="boom")
    return va


async def _with_a_member(stage) -> uuid.UUID:
    va = await _left_behind(stage)
    await stage.seed_row(P1)
    return va


def _tick(stage, reader):
    return run_wiring_retry_tick(stage.factory(), reader=reader)


def _teardown(stage, reader):
    return _teardown_from_ledgers(stage.a, reader.fresh(), stage.factory())


async def _with_a_row_of_a_gone_switch(stage) -> uuid.UUID:
    va = await _left_behind(stage)
    gone = f"recorded hop unresolvable: L2 switch {stage.s1} not found"
    await stage.seed_row(P1, status="FAILED", intended="RELEASED", last_error=gone)
    return va


async def _admin(stage, reader) -> dict:
    """An admin settles the reservation's one row by hand."""
    async with stage.sessions() as s:
        of_a = L2PortAssignment.reservation_id == uuid.UUID(stage.a)
        row = (await s.scalars(select(L2PortAssignment).where(of_a))).one()
    body = WiringRowSettleRequest(reason=REASON, settle_token=settle_token("l2", row))
    args = (uuid.UUID(stage.a), "l2", row.id, uuid.uuid4(), body, stage.factory())
    return await settle_wiring_row(*args, reader=reader)


OTHERS = {
    "an_admins_settle": (_with_a_row_of_a_gone_switch, _admin),
    "a_second_tick": (_left_behind, _tick),
    "a_second_tick_and_an_owed_row": (_with_an_owed_row, _tick),
    "the_teardown": (_left_behind, _teardown),
    "the_teardown_and_a_member": (_with_a_member, _teardown),
}


async def _released_once(stage, va, name) -> None:
    assert await stage.stored(va) == ("RELEASED", []), name
    asked = Counter(stage.deletes)
    assert asked == {(stage.s1, stage.vlan): 1, (stage.s2, stage.vlan): 1}, f"{name}: {asked}"


@pytest.mark.parametrize("first", ["the_tick_first", "the_other_first"])
@pytest.mark.parametrize("other", OTHERS)
async def test_one_of_two_passes_drives_the_delete(stage, other, first):
    """The first pass stops with the allocation read and the release not made, or ends having
    found it named; the second runs to its end; the first goes on."""
    seed, call = OTHERS[other]
    va = await seed(stage)
    real, at_the_release, go_on = (
        vlan_service.release_allocation_if_orphaned,
        asyncio.Event(),
        asyncio.Event(),
    )

    async def _stops(db, va_id):
        if not at_the_release.is_set():
            at_the_release.set()
            await asyncio.wait_for(go_on.wait(), 15)
        return await real(db, va_id)

    async def _both(reader):
        calls = [_tick, call] if first == "the_tick_first" else [call, _tick]
        one = asyncio.create_task(calls[0](stage, reader))
        stopped = asyncio.create_task(at_the_release.wait())
        await asyncio.wait({one, stopped}, timeout=15, return_when=asyncio.FIRST_COMPLETED)
        at_the_release.set()
        await calls[1](stage, reader)
        go_on.set()
        await one

    with patch.object(vlan_service, "release_allocation_if_orphaned", _stops):
        await stage._run([], _both)
    await _released_once(stage, va, f"{other}, {first}")


@pytest.mark.parametrize("other", OTHERS)
async def test_passes_at_the_same_moment_release_once(stage, other):
    seed, call = OTHERS[other]
    rng = random.Random(other)

    async def _later(wait, *args):
        await asyncio.sleep(wait)
        await args[0](*args[1:])

    for n in range(ROUNDS):
        va = await seed(stage)
        stage.deletes.clear()

        async def _both(reader):
            waits = rng.uniform(0, 0.01), rng.uniform(0, 0.01)
            await asyncio.gather(
                _later(waits[0], _tick, stage, reader), _later(waits[1], call, stage, reader)
            )

        await stage._run([], _both)
        await _released_once(stage, va, f"round {n}")


async def test_an_admin_and_the_tick_settle_one_row_once(stage):
    """One of them writes the row, and the other changes nothing of it."""
    rng, by = random.Random(2527), Counter()
    for n in range(ROUNDS):
        stage.a = str(uuid.uuid4())
        await stage.end()
        rid = await stage.seed_row(P1, status="FAILED", vlan_assignment_id=NIL, last_error="b")

        async def _ticks(reader):
            await asyncio.sleep(rng.uniform(0, 0.01))
            await _tick(stage, reader)

        async def _hand(reader):
            try:
                return (await _admin(stage, reader))["outcome"]
            except SettleRefused as refused:
                return refused.status_code

        async def _both(reader):
            answer, _ = await asyncio.gather(_hand(reader), _ticks(reader))
            row = await stage.read("l2", rid)
            assert (row.status, row.revision) == ("RELEASED", 1), f"round {n}"
            assert is_settled_by_hand(row) is (answer == "settled"), f"round {n}: {answer}"
            by[answer] += 1

        await stage._run([], _both)
    assert set(by) <= {"settled", 409}
    print("the admin's answers:", dict(by))


async def test_a_retry_that_numbers_a_join_as_its_reservation_ends_leaves_no_number(stage):
    """A retry reads a pending join of a live reservation while it ends and is torn down, and
    a second process ticks beside both. Two ticks later no allocation is ACTIVE, no row is
    unsettled, and no port is in a VLAN."""
    rng = random.Random(2563)
    left = Counter()
    for n in range(ROUNDS):
        stage.a = str(uuid.uuid4())
        rid = await stage.seed_row(P1, status="FAILED", vlan_assignment_id=NIL, last_error="b")
        members: set[tuple] = set()
        real = stage._execute

        def _execute(driver_path, action, context, real=real, members=members, **kwargs):
            mk = kwargs.get("method_kwargs") or {}
            port = (context.get("HERD_device_id"), mk.get("port"), mk.get("vlan_id"))
            if action == "add_to_vlan":
                members.add(port)
            elif action == "remove_from_vlan":
                members.discard(port)
            return real(driver_path, action, context, **kwargs)

        async def _end(reader):
            await stage.end()
            await _teardown(stage, reader)

        async def _all(reader):
            async def _later(coroutine):
                await asyncio.sleep(rng.uniform(0, 0.03))
                await coroutine

            await asyncio.gather(
                *(_later(c) for c in (_tick(stage, reader), _end(reader), _tick(stage, reader)))
            )

        with patch.object(stage, "_execute", _execute):
            await stage._run(stage.wires(P1), _all)
            left[(await stage.row(rid))[0]] += 1
            await stage.write("l2", rid, claimed_until=None)
            for _ in range(2):
                await stage.tick()
        async with stage.sessions() as s:
            mine = VlanAssignment.reservation_id == uuid.UUID(stage.a)
            assert set(await s.scalars(select(VlanAssignment.status).where(mine))) <= {"RELEASED"}
            of_a = L2PortAssignment.reservation_id == uuid.UUID(stage.a)
            rows = set(await s.scalars(select(L2PortAssignment.status).where(of_a)))
        assert rows == {"RELEASED"}, f"round {n}"
        assert members == set(), f"round {n}"
    print("rows left by the race itself:", dict(left))


async def test_a_reservation_that_ends_after_the_read_is_left_to_a_later_tick(stage):
    """Live when the tick reads, ended before it would write: nothing of it was read."""
    stage.a = str(uuid.uuid4())
    await stage.seed_n1()
    real = owes_nothing.ended_orphaned_allocations

    async def _the_end_comes_after(db, limit):
        found = await real(db, limit)
        await stage.end()
        return found

    with patch.object(owes_nothing, "ended_orphaned_allocations", _the_end_comes_after):
        await stage.tick()
    assert (await stage.n1_status(), stage.deletes) == ("ACTIVE", [])
    await stage.tick()
    await _released_once(stage, stage.n1, "the next tick")


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("step", STEPS)
async def test_a_save_still_running_at_the_end_leaves_no_number_and_no_port(stage, step, order):
    await a_save_beside_the_end(SaveAtTheEndStage(stage.sessions), step, order)


@pytest.mark.parametrize(("scene", "then"), CUT_SCENES)
async def test_a_save_cut_at_every_step_writes_off_no_call_and_keeps_no_undriven_hop(
    stage, scene, then
):
    ends = await a_save_cut_at_every_step(stage, scene, then)
    assert ends["settled"] and ends["left"]


@pytest.mark.parametrize("step", BEFORE_THE_CONNECT)
async def test_a_save_connects_no_pair_once_its_reservation_has_ended(stage, step):
    await a_save_that_outlives_its_reservation(stage, step)


@pytest.mark.parametrize("earlier", ["failed", "cut_off"])
@pytest.mark.parametrize("step", BEFORE_THE_CONNECT)
async def test_a_connect_a_save_holds_at_the_end_is_disconnected(stage, step, earlier):
    await a_connect_whose_save_outlives_its_reservation(stage, step, earlier)


@pytest.mark.parametrize("before", WITH_NO_LIVE_ROW)
@pytest.mark.parametrize("step", BEFORE_THE_CONNECT)
async def test_a_pair_with_no_live_row_is_driven_on_only_where_a_connect_was_cut_off(
    stage, step, before
):
    await a_pair_with_no_live_row_when_its_reservation_ends(stage, step, before)


async def test_the_end_waits_for_the_run_of_a_connect_the_save_has_begun(stage):
    """A save that read its reservation as live stores the connect's run before the freeze
    commits, so no settle of the ended reservation can miss the run."""
    lines, real, ends = CutLines(stage), execution_service.create_execution_run, []
    await lines.save(SAME_KEY)

    async def _freeze() -> None:
        async with stage.sessions() as s:
            await l1_assignment_service.freeze_reservation_wiring(s, l1.RES_ID)

    async def _the_end_comes_now(db, device, driver, sha, action, *args, **kwargs):
        if action == "connect_ports" and PAIR == set(args[3:5]) and not ends:
            ends.append(asyncio.create_task(_freeze()))
            done, _ = await asyncio.wait(ends, timeout=0.5)
            assert not done, "the freeze passed a save that had begun a connect"
        return await real(db, device, driver, sha, action, *args, **kwargs)

    with patch.object(execution_service, "create_execution_run", _the_end_comes_now):
        await lines.save(SAME_KEY_TAGGED)
    assert ends and PAIR in lines.on_switch
    await ends[0]


async def _settled(stage) -> int | None:
    stats = await owes_nothing.settle_ended_reservations(stage.factory(), 9)
    return stats["settled_owing_nothing"]


@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_a_locked_row_is_passed_over_and_settled_by_the_next_tick(stage, layer):
    await stage.end()
    values = {"intended": "ACTIVE", "attempts": 0, "last_error": WIRING_UNRESOLVABLE_REASON}
    model = L1ConnectionAssignment if layer == "l1" else L2PortAssignment
    ports = [{"port_a": f"p{n}"} if layer == "l1" else {"port": f"p{n}"} for n in range(3)]
    if layer == "l2":
        values["vlan_assignment_id"] = NIL
    ids = [await stage.layer_row(layer, **values, **port) for port in ports]
    async with stage.sessions() as holder:
        await holder.execute(select(model).where(model.id == ids[1]).with_for_update())
        counted = await asyncio.wait_for(_settled(stage), 5)
        assert counted == 2
        await holder.rollback()
    assert [(await stage.read(layer, i)).status for i in ids] == ["RELEASED", "FAILED", "RELEASED"]
    assert await _settled(stage) == 1


async def test_a_save_that_lost_its_slot_settles_no_hop_a_newer_save_recorded(stage):
    """The older save's lock connection is ended while it drives Layer 1."""
    held = """
        FROM pg_locks AS l, (SELECT hashtext(:key)::bigint AS k) AS h
        WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1
          AND l.classid::bigint = ((h.k >> 32) & 4294967295)
          AND l.objid::bigint = (h.k & 4294967295)
    """
    key = {"key": f"{WIRING_PASS_LOCK_PREFIX}{l1.RES_ID}"}

    async def _end_its_connection() -> None:
        async with stage.sessions() as s:
            ended = await s.scalars(text(f"SELECT pg_terminate_backend(l.pid) {held}"), key)
            assert list(ended) == [True]
            async with asyncio.timeout(20):
                while await s.scalar(text(f"SELECT count(*) {held}"), key):
                    await asyncio.sleep(0.02)

    await a_save_that_lost_its_slot(stage, _end_its_connection)


async def test_a_claim_taken_while_the_settle_waits_to_write_is_respected(stage):
    """The rows are read under their locks, so a claim waits for the settle's commit and finds
    no FAILED row; a claim that came first keeps the row for its holder."""
    await stage.end()
    soon = datetime.now(timezone.utc) + timedelta(minutes=5)
    values = {"intended": "ACTIVE", "vlan_assignment_id": NIL, "last_error": "boom"}
    held = await stage.layer_row("l2", port="held", claimed_until=soon, **values)
    ended = await stage.layer_row("l2", port="ended", claimed_until=LONG_AGO, **values)
    assert await _settled(stage) == 1
    assert [(await stage.read("l2", i)).status for i in (held, ended)] == ["FAILED", "RELEASED"]
    assert (await stage.read("l2", held)).claimed_until == soon
