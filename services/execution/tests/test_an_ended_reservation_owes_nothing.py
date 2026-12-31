"""What an ended reservation holds and owes nothing for is settled by the retry tick
(WIRE-RETRY-33, WIRE-VLAN-4; issues #2563, #2527, #2294), on in-memory SQLite.

- A pass cut off before it releases an allocation (`_ended_stage.CUTS`): one tick releases it,
  with its VLAN's delete. An allocation a FAILED row names stays, whatever the row says, and a
  live reservation's is not looked at.
- The tick cut off at each step of its own check, and a VLAN's delete that is refused, raises,
  or cannot be judged or started.
- The table of FAILED rows: which are settled, on an ended and on a live reservation.
- Unpaired Layer 1 hops through `handle_reservation_event`: settled by the save that connects
  or drops their lines, kept while they still cannot be paired, settled by the end. One whose
  key a driver call named keeps its row: a save cut off at every step (_unpaired_hops_stage.py).

The races are in test_an_ended_reservation_owes_nothing_live_pg.py.
"""

import functools
import logging
import re
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from app.config import settings
from app.database import Base
from app.models.execution_run import ExecutionRun
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.route_assignment import RouteAssignment
from app.services import (
    l1_assignment_service,
    nats_consumer,
    owes_nothing,
    vlan_service,
    wiring_settle,
)
from app.services.nats_consumer import (
    WIRING_NOT_SIMPLE_CHAIN_REASON,
    WIRING_UNRESOLVABLE_REASON,
)
from app.services.wiring.upstream import TransientUpstreamError
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests import _l1_line as l1
from tests._ended_stage import CUTS, LONG_AGO, NIL, Cut, EndedStage
from tests._held_allocation_stage import P1
from tests._save_at_the_end_stage import ORDERS, STEPS, SaveAtTheEndStage, a_save_beside_the_end
from tests._settle_stage import PACKAGE_PIN
from tests._unpaired_hops_stage import (
    BEFORE_THE_CONNECT,
    CUT_SCENES,
    PAIR,
    SAME_KEY,
    SAME_KEY_TAGGED,
    TAGGED,
    UNTAGGED,
    WITH_NO_LIVE_ROW,
    CutLines,
    Lines,
    a_connect_whose_save_outlives_its_reservation,
    a_pair_with_no_live_row_when_its_reservation_ends,
    a_save_cut_at_every_step,
    a_save_that_lost_its_slot,
    a_save_that_outlives_its_reservation,
)

SOON = timedelta(minutes=5)
CHAIN, GONE = WIRING_NOT_SIMPLE_CHAIN_REASON, WIRING_UNRESOLVABLE_REASON


@pytest.fixture
async def stage():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield EndedStage(async_sessionmaker(engine, expire_on_commit=False))
    await engine.dispose()


@pytest.fixture
async def on_disk(tmp_path):
    """A stage whose database outlives the connection of a process that ended."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/ledger.db")

    @event.listens_for(engine.sync_engine, "connect")
    def _no_wait_for_the_disk(connection, _record):
        connection.execute("PRAGMA synchronous = OFF")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield EndedStage(async_sessionmaker(engine, expire_on_commit=False))
    await engine.dispose()


# --- the allocation of an ended reservation (#2563) ---


@pytest.mark.parametrize("cut", CUTS)
async def test_one_tick_releases_what_a_pass_was_cut_off_before_releasing(stage, cut):
    await CUTS[cut](stage)
    assert await stage.n1_status() == "ACTIVE", "the stage left nothing to release"
    stage.deletes = []

    await stage.tick()

    assert stage.stats["ended_allocations"] == 1
    status, defined = await stage.stored(stage.n1)
    assert (status, defined) == ("RELEASED", [])
    # The join's number was given by the cut tick and no switch defines it yet.
    switches = [] if cut == "join" else sorted([stage.s1, stage.s2])
    assert sorted(stage.deletes) == [(s, stage.vlan) for s in switches]
    if cut != "join":
        await stage.check(held=False)
    assert stage.stats["frozen_unsettled_reservations"] == 0
    stage.deletes = []
    await stage.tick()
    assert (stage.stats["ended_allocations"], stage.deletes) == (0, [])


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("step", STEPS)
async def test_a_save_still_running_at_the_end_leaves_no_number_and_no_port(stage, step, order):
    await a_save_beside_the_end(SaveAtTheEndStage(stage.sessions), step, order)


HOLDS = [
    pytest.param(values, id=name)
    for name, values in {
        "owed": {"intended": "RELEASED", "last_error": "boom"},
        "owed_at_the_cap": {"intended": "RELEASED", "last_error": "boom", "attempts": 99},
        "owed_pinned": {"intended": "RELEASED", "last_error": PACKAGE_PIN},
        "owed_claimed": {"intended": "RELEASED", "last_error": "boom", "claimed": True},
        "join": {"intended": "ACTIVE", "last_error": "boom"},
        "join_untried": {"intended": "ACTIVE", "last_error": None},
        "join_pinned": {"intended": "ACTIVE", "last_error": PACKAGE_PIN},
        "join_with_a_hops_reason": {"intended": "ACTIVE", "last_error": GONE},
        "join_at_the_cap": {"intended": "ACTIVE", "last_error": "boom", "attempts": 99},
        "member": {"status": "ACTIVE", "intended": "ACTIVE"},
    }.items()
]


@pytest.mark.parametrize("values", HOLDS)
async def test_an_allocation_a_row_names_stays_and_so_does_the_row(stage, values):
    values = {"status": "FAILED", **values}
    if values.pop("claimed", False):
        values["claimed_until"] = datetime.now(timezone.utc) + SOON
    await stage.seed_n1()
    rid = await stage.seed_row(P1, **values)
    await stage.end()
    before = await stage.read("l2", rid)
    stats = await owes_nothing.settle_ended_reservations(stage.factory(), 50)
    assert stats == {"settled_owing_nothing": 0, "ended_allocations": 0}
    after = await stage.read("l2", rid)
    assert (after.status, after.revision, after.last_error) == (
        before.status,
        before.revision,
        before.last_error,
    )
    assert await stage.n1_status() == "ACTIVE"


@pytest.mark.parametrize("frozen", [False, None], ids=["live", "no_state_row"])
async def test_a_live_reservations_allocation_is_not_looked_at(stage, frozen):
    va = await stage.new_allocation(700, frozen=frozen)
    await stage.tick()
    assert (stage.stats["ended_allocations"], stage.deletes) == (0, [])
    assert await stage.stored(va) == ("ACTIVE", [stage.s1])


async def test_a_backlog_is_released_oldest_first_one_batch_a_tick(stage, monkeypatch):
    monkeypatch.setattr(settings, "wiring_retry_batch_size", 3)
    ids = [await stage.new_allocation(700 + n, age=9 - n) for n in range(7)]
    oldest_first = list(reversed(ids))
    live = await stage.new_allocation(710, frozen=False, age=-5)
    asked = []
    for _ in range(4):
        await stage.tick()
        asked.append(stage.stats["ended_allocations"])
        released = [(await stage.stored(va))[0] == "RELEASED" for va in oldest_first]
        assert released == [n < sum(asked) for n in range(7)]
    assert asked == [3, 3, 1, 0]
    assert len(stage.deletes) == len(set(stage.deletes)) == 7
    assert (await stage.stored(live))[0] == "ACTIVE"


async def _settled(stage, limit: int) -> int | None:
    stats = await owes_nothing.settle_ended_reservations(stage.factory(), limit)
    return stats["settled_owing_nothing"]


def _check_failures(caplog) -> list:
    action = owes_nothing.CHECK_FAILED_ACTION
    return [r for r in caplog.records if getattr(r, "action", "") == action]


@pytest.mark.parametrize("error", [KeyError, RuntimeError])
async def test_what_one_allocation_raises_keeps_no_other_from_its_release(stage, caplog, error):
    ids = [await stage.new_allocation(700 + n, age=n) for n in range(3)]
    real = nats_consumer._run_vlan_definition_op

    async def _broken(switch, op, vlan, *args, **kwargs):
        if vlan == 700:
            raise error("a password")
        return await real(switch, op, vlan, *args, **kwargs)

    with patch.object(nats_consumer, "_run_vlan_definition_op", _broken):
        await stage.tick()
    assert [(await stage.stored(va))[0] for va in ids] == ["RELEASED"] * 3
    assert [vlan for _, vlan in stage.deletes] == [701, 702]
    (line,) = [
        r for r in caplog.records if getattr(r, "action", "") == owes_nothing.CHECK_FAILED_ACTION
    ]
    assert (line.error_class, line.vlan_assignment_id) == (error.__name__, str(ids[0]))
    assert "a password" not in caplog.text


# --- the tick's own check cut off, and an answer that does not come ---

STEPS = {
    "before_it_reads": (owes_nothing, "ended_orphaned_allocations", False),
    "after_it_read": (owes_nothing, "ended_orphaned_allocations", True),
    "before_the_release": (vlan_service, "release_allocation_if_orphaned", False),
    "after_the_release": (vlan_service, "release_allocation_if_orphaned", True),
    "before_the_delete": (nats_consumer, "_run_vlan_definition_op", False),
    "after_the_delete": (nats_consumer, "_run_vlan_definition_op", True),
}


@pytest.mark.parametrize("step", STEPS)
async def test_the_tick_cut_off_at_a_step_is_finished_by_the_next(stage, step):
    """The number is free after the next tick, and no delete is driven twice. A cut between
    the release and the delete leaves the VLAN on the switch, listed on the row, as it does
    in every release (WIRE-VLAN-12)."""
    target, name, after = STEPS[step]
    va = await stage.new_allocation(700)
    await stage.cut_at(target, name, stage.tick, after=after)
    released_before = (await stage.stored(va))[0] == "RELEASED"
    assert released_before is (
        step in ("after_the_release", "before_the_delete", "after_the_delete")
    )
    await stage.tick()
    assert (await stage.stored(va))[0] == "RELEASED"
    assert stage.stats["ended_allocations"] == (0 if released_before else 1)
    undriven = step in ("after_the_release", "before_the_delete")
    assert stage.deletes == ([] if undriven else [(stage.s1, 700)])
    assert (await stage.stored(va))[1] == ([stage.s1] if released_before else [])


async def _raises(*_args, **_kwargs):
    raise TransientUpstreamError("cabling said secret-text")


ANSWERS = ["refused", "driver_raises", "inventory_down", "cabling_down"]


@pytest.mark.parametrize("answer", ANSWERS)
async def test_a_delete_that_is_not_confirmed_leaves_the_vlan_listed(stage, answer, caplog):
    va = await stage.new_allocation(700)
    if answer == "refused":
        stage.refuse = {(stage.s1, "delete_vlan")}
    elif answer == "driver_raises":
        stage.broken = {stage.s1}
    elif answer == "inventory_down":
        stage._device = _raises
    else:
        # Cabling is asked about another allocation of the number.
        await stage.new_allocation(700, frozen=False, fabric_id=uuid.uuid4())
        stage.fabric_id = _raises
    await stage.tick()
    assert await stage.stored(va) == ("RELEASED", [stage.s1])
    assert stage.stats["ended_allocations"] == 1
    sent = len(stage.deletes)
    assert (sent > 0) is (answer == "refused")
    await stage.tick()
    assert (stage.stats["ended_allocations"], len(stage.deletes)) == (0, sent)


async def test_a_switch_inventory_cannot_answer_for_is_read_once_a_tick(stage):
    ids = [await stage.new_allocation(700 + n) for n in range(3)]
    reads = []

    async def _down(device_id, client=None):
        reads.append(device_id)
        raise TransientUpstreamError("inventory is down")

    stage._device = _down
    await stage.tick()
    assert reads == [stage.s1]
    assert [await stage.stored(va) for va in ids] == [("RELEASED", [stage.s1])] * 3


async def test_a_step_that_raises_is_logged_by_class_and_the_tick_goes_on(stage, caplog):
    await stage.seed_n1()
    owed = await stage.seed_row(P1, status="FAILED", intended="RELEASED", last_error="boom")
    await stage.end()
    broken = AsyncMock(side_effect=RuntimeError("secret-text"))
    with (
        patch.object(owes_nothing, "_settle", broken),
        patch.object(owes_nothing, "ended_orphaned_allocations", broken),
    ):
        await stage.tick()
    assert stage.stats["settled_owing_nothing"] is None
    assert stage.stats["ended_allocations"] is None
    lines = [
        r for r in caplog.records if getattr(r, "action", "") == owes_nothing.CHECK_FAILED_ACTION
    ]
    assert [r.error_class for r in lines] == ["RuntimeError"] * 3
    assert "secret-text" not in caplog.text
    assert (await stage.row(owed))[0] == "RELEASED"


@pytest.mark.parametrize("broken", [L1ConnectionAssignment, L2PortAssignment])
async def test_a_ledger_that_raises_keeps_no_other_from_its_turn(stage, broken, caplog):
    """The other ledger's row is settled in the same tick, and the count says it is not whole."""
    rows = {
        "l1": await stage.layer_row("l1", **L1_HOP),
        "l2": await stage.layer_row("l2", **L2_JOIN),
    }
    await stage.end()
    real = owes_nothing._settle

    async def _one_raises(db, model, *args, **kwargs):
        if model is broken:
            raise RuntimeError("secret-text")
        return await real(db, model, *args, **kwargs)

    with patch.object(owes_nothing, "_settle", _one_raises):
        await stage.tick()
    kept = "l1" if broken is L1ConnectionAssignment else "l2"
    for layer, rid in rows.items():
        status = (await stage.read(layer, rid)).status
        assert status == ("FAILED" if layer == kept else "RELEASED")
    assert stage.stats["settled_owing_nothing"] is None
    (line,) = _check_failures(caplog)
    assert line.error_class == "RuntimeError" and broken.__tablename__ in line.getMessage()
    assert "secret-text" not in caplog.text
    await stage.tick()
    assert stage.stats["settled_owing_nothing"] == 1


# --- which rows are settled ---

L2_JOIN = {"port": P1, "vlan_assignment_id": NIL, "intended": "ACTIVE", "attempts": 3}
L1_HOP = {"intended": "ACTIVE", "attempts": 0, "last_error": CHAIN}
# (layer, the row's values, settled once its reservation has ended).
ROWS = {
    "join": ("l2", {**L2_JOIN, "last_error": "boom"}, True),
    "join_with_no_error": ("l2", {**L2_JOIN, "last_error": None}, True),
    "join_pinned": ("l2", {**L2_JOIN, "last_error": PACKAGE_PIN}, True),
    "join_at_the_cap": ("l2", {**L2_JOIN, "last_error": "boom", "attempts": 99}, True),
    "join_whose_claim_ended": ("l2", {**L2_JOIN, "claimed_until": LONG_AGO}, True),
    "join_claimed": ("l2", {**L2_JOIN, "claimed_until": "soon"}, False),
    "join_with_a_number": ("l2", {**L2_JOIN, "vlan_assignment_id": "n1"}, False),
    "removal_on_no_number": ("l2", {**L2_JOIN, "intended": "RELEASED"}, False),
    "member_on_no_number": ("l2", {**L2_JOIN, "status": "ACTIVE"}, False),
    "chain_hop": ("l1", L1_HOP, True),
    "gone_hop": ("l1", {**L1_HOP, "last_error": GONE}, True),
    "hop_claimed": ("l1", {**L1_HOP, "claimed_until": "soon"}, False),
    "hop_with_an_attempt": ("l1", {**L1_HOP, "attempts": 1}, False),
    "hop_that_owes_a_removal": ("l1", {**L1_HOP, "intended": "RELEASED"}, False),
    "pair_of_a_broken_package": ("l1", {**L1_HOP, "last_error": PACKAGE_PIN}, False),
    "pair_with_no_error": ("l1", {**L1_HOP, "last_error": None}, False),
    "pair_connected": ("l1", {**L1_HOP, "status": "ACTIVE"}, False),
    "l3_pin": ("l3", {"intended": "ACTIVE", "attempts": 0, "last_error": GONE}, False),
}


@pytest.mark.parametrize("ended", [True, False], ids=["ended", "live"])
@pytest.mark.parametrize("kind", ROWS)
async def test_the_rows_that_owe_nothing_are_settled_once_the_reservation_ended(stage, kind, ended):
    layer, values, owes_none = ROWS[kind]
    await stage.seed_n1()
    values = dict(values)
    if values.get("vlan_assignment_id") == "n1":
        values["vlan_assignment_id"] = stage.n1
    if values.get("claimed_until") == "soon":
        values["claimed_until"] = datetime.now(timezone.utc) + SOON
    rid = await stage.layer_row(layer, **values)
    if ended:
        await stage.end()
    before = await stage.read(layer, rid)

    settled = await _settled(stage, 5)

    row = await stage.read(layer, rid)
    if not (ended and owes_none):
        assert settled == 0
        assert (row.revision if layer != "l3" else None) == (
            before.revision if layer != "l3" else None
        )
        assert (row.status, row.last_error) == (before.status, before.last_error)
        return
    assert settled == 1
    assert (row.status, row.intended, row.claimed_until) == ("RELEASED", "RELEASED", None)
    assert row.released_at is not None and row.attempts == before.attempts
    because = owes_nothing.HOP_ENDED if layer == "l1" else owes_nothing.JOIN_ENDED
    was = f"; it was: {before.last_error}" if before.last_error else ""
    assert row.last_error == because + was
    assert not wiring_settle.is_settled_by_hand(row)


async def test_a_tick_settles_a_batch_of_rows_and_drives_nothing_for_them(stage, monkeypatch):
    monkeypatch.setattr(settings, "wiring_retry_batch_size", 2)
    await stage.end()
    for n in range(3):
        await stage.layer_row("l2", **{**L2_JOIN, "port": f"p{n}"})
        await stage.layer_row("l1", **{**L1_HOP, "port_a": f"p{n}"})
    counts = []
    for _ in range(3):
        assert await stage.tick() == []
        counts.append(
            (stage.stats["settled_owing_nothing"], stage.stats["frozen_unsettled_reservations"])
        )
    assert counts == [(4, 1), (2, 0), (0, 0)]


@pytest.mark.parametrize("left", ["allocation", "join", "nothing"])
async def test_the_ticks_line_is_logged_when_it_only_settled(stage, left, caplog):
    """The line carries both counts, and is INFO when either is above zero."""
    if left == "allocation":
        await stage.new_allocation(700)
    if left == "join":
        await stage.layer_row("l2", **L2_JOIN)
        await stage.end()
    with caplog.at_level(logging.DEBUG, logger="app.services.wiring_retry_service"):
        await stage.tick()
    (line,) = [r for r in caplog.records if getattr(r, "action", "") == "wiring_retry_tick"]
    assert (line.rows_due, line.excluded_not_retryable, line.excluded_frozen) == (0, 0, 0)
    assert (line.ended_allocations, line.settled_owing_nothing) == (
        int(left == "allocation"),
        int(left == "join"),
    )
    assert line.levelno == (logging.DEBUG if left == "nothing" else logging.INFO)


@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_the_oldest_rows_are_settled_first(stage, layer):
    await stage.end()
    kind = L1_HOP if layer == "l1" else L2_JOIN
    ids = {}
    for age in (2, 0, 1):
        port = {"port_a": f"0/9/{age}"} if layer == "l1" else {"port": f"0/9/{age}"}
        values = {**kind, **port, "created_at": LONG_AGO + timedelta(minutes=age)}
        ids[age] = await stage.layer_row(layer, **values)
    for age in range(3):
        assert await _settled(stage, 1) == 1
        assert (await stage.read(layer, ids[age])).status == "RELEASED", age


async def test_the_rows_of_a_named_reservation_that_has_not_ended_stay(stage):
    ids = [await stage.layer_row("l2", **L2_JOIN), await stage.layer_row("l1", **L1_HOP)]
    named = functools.partial(
        owes_nothing.settle_rows_of_the_ended, stage.factory(), reservation_id=stage.a
    )
    assert await named() == 0
    await stage.end()
    assert await named() == len(ids)


async def test_a_join_claimed_when_the_reservation_ended_is_settled_once_the_claim_ends(stage):
    """#2527: the teardown leaves the claimed row, no retry drives it, and the first tick
    after the claim settles it."""
    rid = await stage.layer_row(
        "l2", **{**L2_JOIN, "claimed_until": datetime.now(timezone.utc) + SOON}
    )
    await stage.end()
    await stage.teardown()
    await stage.tick()
    assert (await stage.row(rid))[0] == "FAILED"
    assert stage.stats["frozen_unsettled_reservations"] == 1
    await stage.write("l2", rid, claimed_until=LONG_AGO)
    assert await stage.tick() == []
    assert (await stage.row(rid))[:2] == ("RELEASED", "RELEASED")
    assert stage.stats["frozen_unsettled_reservations"] == 0


async def test_a_live_reservations_join_on_no_number_is_joined(stage):
    await stage.seed_n1()
    rid = await stage.layer_row("l2", **{**L2_JOIN, "last_error": "boom", "attempts": 1})
    assert await stage.tick(P1) == [("add_to_vlan", P1, stage.vlan)]
    assert await stage.row(rid) == ("ACTIVE", "ACTIVE", stage.n1)


async def test_a_claim_taken_between_the_read_and_the_write_is_respected(on_disk):
    """SQLite has no row locks, so there the write's own question is the whole guard."""
    rid = await on_disk.layer_row("l1", **L1_HOP)
    await on_disk.end()
    engine, claimed = on_disk.sessions.kw["bind"].sync_engine, []

    @event.listens_for(engine, "before_cursor_execute")
    def _claimed_first(_conn, _cursor, statement, *_args):
        if statement.startswith("UPDATE l1_connection_assignments") and not claimed:
            claimed.append(True)
            with closing(sqlite3.connect(engine.url.database)) as other, other:
                other.execute(
                    "UPDATE l1_connection_assignments "
                    "SET claimed_until = '2099-01-01 00:00:00.000000'"
                )

    assert await _settled(on_disk, 5) == 0
    assert claimed and (await on_disk.read("l1", rid)).status == "FAILED"


async def test_the_teardown_settles_its_own_rows_and_no_other_reservations(stage):
    await stage.end()
    mine = [await stage.layer_row("l2", **L2_JOIN), await stage.layer_row("l1", **L1_HOP)]
    async with stage.sessions() as s:
        from app.models.reservation_wiring_state import ReservationWiringState

        s.add(ReservationWiringState(reservation_id=uuid.UUID(stage.e), frozen=True))
        await s.commit()
    other = await stage.layer_row("l1", stage.e, **L1_HOP)
    assert await stage.teardown() == []
    assert [(await stage.read(x, r)).status for x, r in zip(("l2", "l1"), mine, strict=True)] == [
        "RELEASED"
    ] * 2
    assert (await stage.read("l1", other)).status == "FAILED"


# --- unpaired Layer 1 hops, through the real event handler (#2294) ---


@pytest.fixture
def lines(stage):
    return Lines(stage)


async def test_the_save_that_connects_or_drops_a_line_settles_its_unpaired_hops(lines):
    """The four versions of issue #2294."""
    await lines.save(UNTAGGED)
    assert (await lines.active(), await lines.failed()) == (0, [CHAIN] * 4)
    await lines.save([])
    assert (await lines.active(), await lines.failed()) == (0, [])
    await lines.save(TAGGED)
    assert (await lines.active(), await lines.failed()) == (2, [])
    await lines.save(TAGGED)
    assert (await lines.active(), await lines.failed()) == (2, [])
    settled = [e for s, _, e in await lines.stage.l1_rows() if s == "RELEASED"]
    assert settled == [f"{owes_nothing.HOP_PAIRED}; it was: {CHAIN}"] * 4
    assert not [call for call in lines.calls if call[0] == "disconnect_ports"]
    status = await lines.stage.status_rows()
    assert sorted(row["status"] for row in status.values()) == ["ACTIVE"] * 2 + ["RELEASED"] * 4


async def test_the_save_after_an_unpaired_one_may_connect_it_at_once(lines):
    """And it settles the hops of its own reservation alone."""
    foreign = await lines.stage.layer_row("l1", lines.stage.e, **L1_HOP)
    await lines.save(UNTAGGED)
    await lines.save(TAGGED)
    assert (await lines.active(), await lines.failed()) == (2, [])
    assert (await lines.stage.read("l1", foreign)).status == "FAILED"


async def test_a_hop_that_still_cannot_be_paired_keeps_its_row(lines):
    """Two hops name a device inventory no longer has. One line is redrawn, one is kept."""
    gone = str(uuid.uuid4())
    kept = l1._wire(gone, "eth0", l1.SWITCH_ID, "0/0/3")
    dropped = l1._wire(gone, "eth0", l1.SWITCH_ID, "0/0/5")
    await lines.save([kept, dropped])
    async with lines.stage.sessions() as s:
        rows = {r.port_a: r.id for r in await s.scalars(select(L1ConnectionAssignment))}
    assert await lines.failed() == [GONE, GONE]
    await lines.save([kept, *TAGGED[:2]])
    assert (await lines.active(), await lines.failed()) == (1, [GONE])
    assert (await lines.stage.read("l1", rows["0/0/3"])).status == "FAILED"
    assert (await lines.stage.read("l1", rows["0/0/5"])).status == "RELEASED"


async def test_the_end_of_the_reservation_settles_its_unpaired_hops(lines):
    await lines.save(UNTAGGED)
    await lines.end()
    assert await lines.failed() == []
    settled = [error for _, _, error in await lines.stage.l1_rows()]
    assert settled == [f"{owes_nothing.HOP_ENDED}; it was: {CHAIN}"] * 4


async def test_a_hop_between_two_ports_of_one_name_is_settled_after_its_port_was_driven(lines):
    """The switch's port 0/0/1 goes to a port the device calls 0/0/1 too. A connect of that switch
    port and another is no call for the hop, so the hop owes nothing."""
    same_name = [
        l1._wire(l1.SWITCH_ID, "0/0/1", l1.DUT1, "0/0/1"),
        l1._wire(l1.SWITCH_ID, "0/0/2", l1.DUT2, "0/0/2"),
    ]
    line = [{**wire, "edge_key": "edge-0"} for wire in same_name]
    await lines.save(line)
    assert await lines.active() == 1
    await lines.save([{**line[0], "device_b_id": l1.GONE_ID}, line[1]])
    assert await lines.failed() == [GONE]
    await lines.end()
    assert await lines.failed() == []


async def test_an_apply_that_raises_settles_no_hop_until_it_is_applied_again(lines):
    await lines.save(UNTAGGED)
    with (
        patch.object(
            nats_consumer, "_apply_wiring_pairs", AsyncMock(side_effect=TransientUpstreamError("x"))
        ),
        pytest.raises(TransientUpstreamError),
    ):
        await lines.save(TAGGED)
    assert await lines.failed() == [CHAIN] * 4
    lines.version -= 1
    await lines.save(TAGGED)
    assert (await lines.active(), await lines.failed()) == (2, [])


PAIR_ROWS = {
    "owes_a_disconnect": {"intended": "RELEASED", "last_error": "boom", "attempts": 1},
    "parked": {"intended": "RELEASED", "last_error": "build intent gone", "attempts": 0},
    "pinned_build": {"intended": "ACTIVE", "last_error": PACKAGE_PIN, "attempts": 0},
}


@pytest.mark.parametrize("kind", PAIR_ROWS)
async def test_a_hop_with_the_key_of_a_port_pairs_row_leaves_that_row_as_it_is(lines, kind):
    """The hop's first end is the switch, and its two port names are the pair's."""
    stage = lines.stage
    key = {"switch_device_id": uuid.UUID(l1.SWITCH_ID), "port_a": "0/0/1", "port_b": "0/0/2"}
    rid = await stage.layer_row("l1", **key, **PAIR_ROWS[kind])
    before = await stage.read("l1", rid)
    hop = l1._wire(l1.SWITCH_ID, "0/0/2", str(uuid.uuid4()), "0/0/1")
    await owes_nothing.record_unpaired_hops(uuid.UUID(stage.a), [(hop, GONE)], stage.factory())
    row = await stage.read("l1", rid)
    assert (row.revision, row.intended, row.last_error) == (0, before.intended, before.last_error)
    assert len(await stage.l1_rows()) == 1
    await owes_nothing.settle_paired_hops(uuid.UUID(stage.a), [], stage.factory())
    assert (await stage.read("l1", rid)).status == "FAILED"


async def test_a_hop_recorded_again_takes_the_new_reason_on_its_row(lines, caplog):
    stage, hop = lines.stage, l1._wire(l1.DUT1, "eth0", l1.SWITCH_ID, "0/0/1")
    for reason in (GONE, CHAIN):
        args = (uuid.UUID(stage.a), [(hop, reason)], stage.factory())
        await owes_nothing.record_unpaired_hops(*args)
    assert await stage.l1_rows() == [("FAILED", "ACTIVE", CHAIN)]
    assert owes_nothing.HOP_KEY_TAKEN_ACTION not in {
        getattr(r, "action", "") for r in caplog.records
    }


async def test_a_hop_that_was_settled_is_recorded_when_it_cannot_be_paired_again(lines):
    """A RELEASED row of the key, a settled hop's or a port pair's, keeps no hop from its row."""
    stage, hop = lines.stage, l1._wire(l1.DUT1, "eth0", l1.SWITCH_ID, "0/0/1")
    recorded = (uuid.UUID(stage.a), [(hop, GONE)], stage.factory())
    await owes_nothing.record_unpaired_hops(*recorded)
    await owes_nothing.settle_paired_hops(uuid.UUID(stage.a), [], stage.factory())
    ((status, _intended, reason),) = await stage.l1_rows()
    assert (status, reason) == ("RELEASED", f"{owes_nothing.HOP_PAIRED}; it was: {GONE}")
    await owes_nothing.record_unpaired_hops(*recorded)
    assert sorted(row[0] for row in await stage.l1_rows()) == ["FAILED", "RELEASED"]


async def test_a_key_that_is_taken_keeps_no_other_hop_from_its_row(lines):
    """The hop after it is recorded, and a reservation's hops are held to its own rows alone."""
    stage = lines.stage
    key = {"switch_device_id": uuid.UUID(l1.SWITCH_ID), "port_a": "0/0/1", "port_b": "0/0/2"}
    await stage.layer_row("l1", **key, **PAIR_ROWS["owes_a_disconnect"])
    taken = l1._wire(l1.SWITCH_ID, "0/0/1", str(uuid.uuid4()), "0/0/2")
    free = l1._wire(l1.SWITCH_ID, "0/0/3", str(uuid.uuid4()), "0/0/4")
    for res in (stage.a, stage.e):
        args = (uuid.UUID(res), [(taken, GONE), (free, GONE)], stage.factory())
        await owes_nothing.record_unpaired_hops(*args)
    assert sorted(await lines.failed()) == ["boom", GONE]
    stage.a = stage.e
    assert await lines.failed() == [GONE, GONE]


async def test_a_failed_connect_whose_line_was_dropped_is_still_disconnected(lines):
    """A connect that failed may have landed: the switch is asked, no row is written off."""
    lines.fail_pairs = {frozenset({"0/0/1", "0/0/2"})}
    await lines.save(TAGGED[:2])
    lines.fail_pairs = set()
    await lines.save([])
    assert ("disconnect_ports", "0/0/1", "0/0/2") in lines.calls
    assert await lines.failed() == []


async def _pair_row(stage: EndedStage) -> L1ConnectionAssignment:
    async with stage.sessions() as s:
        rows = await s.scalars(select(L1ConnectionAssignment))
        (row,) = [r for r in rows if {r.port_a, r.port_b} == PAIR]
        return row


async def _connect_cut_off(lines) -> None:
    """The save after an unpaired one connects the pair on the hop's own row, and the process
    ends after the switch has answered and before the connect is recorded."""
    real = l1_assignment_service.record_l1_connect

    async def _cut(db, res, switch, port_a, port_b, *args, **kwargs):
        if {port_a, port_b} == PAIR:
            raise Cut
        return await real(db, res, switch, port_a, port_b, *args, **kwargs)

    await lines.save(SAME_KEY)
    with patch.object(l1_assignment_service, "record_l1_connect", _cut), pytest.raises(Cut):
        await lines.save(SAME_KEY_TAGGED)
    assert any(c[0] == "connect_ports" and set(c[1:]) == PAIR for c in lines.calls)
    row = await _pair_row(lines.stage)
    assert (row.status, row.attempts) == ("FAILED", 0)
    await lines.stage.write("l1", row.id, claimed_until=LONG_AGO)


@pytest.mark.parametrize("then", ["ended", "ended_under_the_claim", "dropped"])
async def test_a_hops_row_a_connect_was_driven_on_is_not_written_off(lines, then):
    """The connect may have landed: the row stays FAILED, or the pair's disconnect is driven."""
    await _connect_cut_off(lines)
    stage, row = lines.stage, await _pair_row(lines.stage)
    if then == "dropped":
        await lines.save([])
    else:
        if then == "ended_under_the_claim":
            soon = datetime.now(timezone.utc) + SOON
            await stage.write("l1", row.id, claimed_until=soon)
        await lines.end()
        await stage.write("l1", row.id, claimed_until=LONG_AGO)
        await owes_nothing.settle_ended_reservations(stage.factory(), 50)
    asked = any(c[0] == "disconnect_ports" and set(c[1:]) == PAIR for c in lines.calls)
    assert asked or (await _pair_row(stage)).status == "FAILED", (await _pair_row(stage)).last_error


# kind: (what the run's row has beside a wiring pass's connect of the hop's key, settled)
BY_HAND = {"initiator": "user", "port_a": None, "port_b": None}
RUNS = {
    "as_stored": ({}, False),
    "ports_the_other_way": ({"port_a": "0/0/2", "port_b": "0/0/1"}, False),
    "of_a_disconnect": ({"action": "disconnect_ports"}, False),
    "of_a_call_that_failed": ({"status": "FAILED"}, False),
    "of_another_action_on_both_ports": ({"action": "status"}, False),
    "by_hand_with_its_ports_in_the_arguments": (BY_HAND, False),
    "by_hand_spelled_another_way": ({"initiator": "retry", "port_a": "1", "port_b": "2"}, False),
    "of_an_earlier_release": ({"initiator": "unknown"}, False),
    "by_hand_of_no_pair": ({**BY_HAND, "action": "status"}, True),
    "of_its_first_port_alone": ({"port_b": "0/0/3"}, True),
    "of_its_second_port_alone": ({"port_a": "0/0/3"}, True),
    "of_one_of_its_ports_twice": ({"port_b": "0/0/1"}, True),
    "of_a_login": ({"action": "login", "port_a": None, "port_b": None}, True),
    "on_another_switch": ({"device_id": uuid.uuid4()}, True),
    "of_another_reservation": ({"reservation_id": uuid.uuid4()}, True),
    "of_no_reservation": ({"reservation_id": None, "initiator": "user"}, True),
}


async def _store_run(stage: EndedStage, switch: uuid.UUID, values: dict) -> None:
    """A wiring pass's connect of the hop's key, with `values` in place of its own."""
    run = {
        "device_id": switch,
        "driver_id": uuid.uuid4(),
        "driver_sha256": "sha",
        "action": "connect_ports",
        "user_id": NIL,
        "initiator": "wiring",
        "reservation_id": uuid.UUID(stage.a),
        "port_a": "0/0/1",
        "port_b": "0/0/2",
    }
    async with stage.sessions() as s:
        s.add(ExecutionRun(**{**run, **values}))
        await s.commit()


@pytest.mark.parametrize("kind", RUNS)
async def test_the_run_history_says_whether_a_call_was_sent_for_a_hops_key(stage, kind):
    """So a hop an earlier release wrote over a port pair's row is not written off either."""
    values, settled = RUNS[kind]
    switch = uuid.uuid4()
    key = {"switch_device_id": switch, "port_a": "0/0/1", "port_b": "0/0/2"}
    rid = await stage.layer_row("l1", **{**L1_HOP, **key})
    await _store_run(stage, switch, values)
    await stage.end()
    await owes_nothing.settle_ended_reservations(stage.factory(), 50)
    assert (await stage.read("l1", rid)).status == ("RELEASED" if settled else "FAILED")


# state: (the key's row, a run beside a wiring pass's connect of the key, driven on after the end)
A_CONNECT: dict = {}
NOW_RELEASED = {"status": "RELEASED", "released_at": "soon"}
DRIVEN_ON = {
    "nothing": (None, None, False),
    "a_hop": (L1_HOP, None, False),
    "a_hop_and_a_connect_by_hand": (L1_HOP, BY_HAND, True),
    "a_failed_connect": ({"intended": "ACTIVE", "last_error": "boom"}, None, True),
    "a_pair_that_is_connected": ({"status": "ACTIVE", "intended": "ACTIVE"}, None, True),
    "a_failed_connect_of_another_reservation": ({"reservation_id": uuid.uuid4()}, None, False),
    "a_failed_connect_on_another_switch": ({"switch_device_id": uuid.uuid4()}, None, False),
    "a_connect": (None, A_CONNECT, True),
    "a_connect_with_its_ports_the_other_way": (
        None,
        {"port_a": "0/0/2", "port_b": "0/0/1"},
        True,
    ),
    "a_connect_by_hand": (None, {"initiator": "user"}, True),
    "a_connect_by_hand_with_its_ports_in_the_arguments": (None, BY_HAND, False),
    "a_disconnect": (None, {"action": "disconnect_ports"}, False),
    "a_connect_of_its_first_port_alone": (None, {"port_b": "0/0/3"}, False),
    "a_connect_of_its_second_port_alone": (None, {"port_a": "0/0/3"}, False),
    "a_connect_of_one_of_its_ports_twice": (None, {"port_b": "0/0/1"}, False),
    "a_connect_on_another_switch": (None, {"device_id": uuid.uuid4()}, False),
    "a_connect_of_another_reservation": (None, {"reservation_id": uuid.uuid4()}, False),
    "released_since_the_connect": (NOW_RELEASED, A_CONNECT, False),
    "released_before_the_connect": (
        {**NOW_RELEASED, "released_at": LONG_AGO},
        A_CONNECT,
        True,
    ),
    "another_pair_released_since": ({**NOW_RELEASED, "port_b": "0/0/3"}, A_CONNECT, True),
    "another_pair_of_its_second_port_released_since": (
        {**NOW_RELEASED, "port_a": "0/0/0"},
        A_CONNECT,
        True,
    ),
}


@pytest.mark.parametrize("state", DRIVEN_ON)
async def test_a_connect_is_driven_on_after_the_end_only_where_one_may_have_landed(stage, state):
    """The question a save asks of its reservation's own rows and runs, ports in any order."""
    row, run, driven_on = DRIVEN_ON[state]
    switch, mine = uuid.uuid4(), uuid.UUID(stage.a)
    key = {"switch_device_id": switch, "port_a": "0/0/1", "port_b": "0/0/2"}
    if row is not None:
        values = {**key, **row}
        if values.get("released_at") == "soon":
            values["released_at"] = datetime.now(timezone.utc) + SOON
        await stage.layer_row("l1", **values)
    if run is not None:
        await _store_run(stage, switch, run)
    async with stage.sessions() as s:
        asked = await owes_nothing.may_have_been_driven(s, mine, switch, "0/0/2", "0/0/1")
    assert asked is driven_on


async def test_the_run_of_a_connect_is_stored_before_the_switch_is_asked(on_disk):
    """What makes a missing run a proof: another connection reads the run when the call is sent."""
    lines = Lines(on_disk)
    seen, real = [], nats_consumer._run_driver_with_retry

    async def _asked(driver_path, action, *args, **kwargs):
        if action == "connect_ports":
            async with lines.stage.sessions() as s:
                runs = await s.scalars(select(ExecutionRun).where(ExecutionRun.action == action))
                ports = kwargs["method_kwargs"]
                seen.append(
                    (ports["port_a"], ports["port_b"]) in {(r.port_a, r.port_b) for r in runs}
                )
        return await real(driver_path, action, *args, **kwargs)

    with patch.object(nats_consumer, "_run_driver_with_retry", _asked):
        await lines.save(TAGGED)
    assert seen == [True, True]


def test_no_code_deletes_a_run():
    """The other half: a history that is pruned would make a driven hop read as undriven. Code
    that prunes it has to change `owes_nothing.undriven_hop` first."""
    service = Path(__file__).resolve().parents[1]
    files = [*service.glob("app/**/*.py"), *service.glob("migrations/versions/*.py")]
    assert len(files) > 50
    deletes = re.compile(
        r"delete\(\s*(ExecutionRun\b|_?runs\b)|_?runs(\.c)?\.delete\(|(DELETE\s+FROM|TRUNCATE)[^;]*execution_runs",
        re.IGNORECASE,
    )
    assert [f.name for f in files if deletes.search(f.read_text())] == []


@pytest.mark.parametrize(("scene", "then"), CUT_SCENES)
async def test_a_save_cut_at_every_step_writes_off_no_call_and_keeps_no_undriven_hop(
    on_disk, scene, then
):
    ends = await a_save_cut_at_every_step(on_disk, scene, then)
    # Cuts before and after the connect's run was stored.
    assert ends["settled"] and ends["left"]


@pytest.mark.parametrize("step", BEFORE_THE_CONNECT)
async def test_a_save_connects_no_pair_once_its_reservation_has_ended(on_disk, step):
    await a_save_that_outlives_its_reservation(on_disk, step)


@pytest.mark.parametrize("earlier", ["failed", "cut_off"])
@pytest.mark.parametrize("step", BEFORE_THE_CONNECT)
async def test_a_connect_a_save_holds_at_the_end_is_disconnected(on_disk, step, earlier):
    await a_connect_whose_save_outlives_its_reservation(on_disk, step, earlier)


@pytest.mark.parametrize("before", WITH_NO_LIVE_ROW)
@pytest.mark.parametrize("step", BEFORE_THE_CONNECT)
async def test_a_pair_with_no_live_row_is_driven_on_only_where_a_connect_was_cut_off(
    on_disk, step, before
):
    await a_pair_with_no_live_row_when_its_reservation_ends(on_disk, step, before)


async def test_a_save_that_lost_its_slot_settles_no_hop_a_newer_save_recorded(stage):
    asked, real = [], nats_consumer.WiringPassSlot.ensure_held

    async def _ensure_held(slot, *args):
        asked.append(slot)
        await real(slot, *args)

    async def _lose():
        asked[0].held = False

    with patch.object(nats_consumer.WiringPassSlot, "ensure_held", _ensure_held):
        await a_save_that_lost_its_slot(stage, _lose)


async def test_a_hop_whose_key_was_connected_before_keeps_its_row_and_its_reason_is_current(
    lines, caplog
):
    """The price of the run history: the row waits for a save that connects its key, or for an
    admin. It is a hop's own row and no port pair's, so no warning says otherwise."""
    cut = CutLines(lines.stage)
    for wires in (SAME_KEY_TAGGED, [], SAME_KEY, SAME_KEY):
        await cut.save(wires)
    (row,) = [r for r in await cut.rows() if r.status != "RELEASED"]
    args = (uuid.UUID(lines.stage.a), [(SAME_KEY[1], GONE)], lines.stage.factory())
    await owes_nothing.record_unpaired_hops(*args)
    assert (await lines.stage.read("l1", row.id)).last_error == GONE
    assert owes_nothing.HOP_KEY_TAKEN_ACTION not in {
        getattr(r, "action", "") for r in caplog.records
    }
    await cut.save([])
    await cut.end()
    await owes_nothing.settle_ended_reservations(lines.stage.factory(), 50)
    assert await cut.failed() == [GONE]


def test_every_ledger_with_failed_rows_is_judged_here_or_named_as_left_out():
    """A Layer 3 pin that records no routes is released by the terminal teardown itself, and
    any other may have left routes on the switch."""
    judged = {L1ConnectionAssignment, L2PortAssignment}
    assert set(wiring_settle.SETTLE_MODELS.values()) == judged | {RouteAssignment}
