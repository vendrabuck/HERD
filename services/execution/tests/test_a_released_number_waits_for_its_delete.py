"""A released VLAN number waits for its delete (WIRE-VLAN-14): the number of an allocation is
counted as in use from its release until each switch it lists has had its delete driven or given
up, for every pass that releases one and for the undo of a definition that was not recorded, and
it is free again after every ending. On SQLite; the same steps, and the two writers that meet, run
on PostgreSQL 16 in test_a_released_number_waits_for_its_delete_live_pg.py.

`test_one_function_*` read the service's source: what assigns a number, what starts a
create_vlan, and what starts a delete_vlan are one function each.
"""

import ast
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from app.database import Base
from app.models.execution_run import ExecutionRun
from app.models.vlan_assignment import VlanAssignment
from app.services import vlan_service
from app.services.vlan_service import NumberHold
from app.services.wiring_claim import (
    claim_budget,
    claim_is_live,
    claim_until,
    in_utc,
    one_call_margin,
)
from app.services.wiring_step import (
    CREATE_WAITS_FOR_A_DELETE,
    DELETE_WITHOUT_A_HOLD,
    create_refusal,
    start_vlan_create,
    why_not_started,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._held_allocation_stage import P1, P3, reservation_preferring
from tests._number_hold_stage import (
    CALLERS,
    GIVEN_UP,
    RELEASES,
    HoldStage,
    a_cut_off_pass_frees_the_number_by_its_time,
    a_delete_given_up_frees_the_number,
    every_step_counts_the_number,
)

engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
Sessions = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def _tables():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
def stage():
    return HoldStage(Sessions)


@pytest.mark.parametrize("caller", CALLERS)
async def test_the_number_is_counted_at_every_step_of_its_delete(stage, caller):
    await every_step_counts_the_number(stage, caller)


@pytest.mark.parametrize("how", GIVEN_UP)
async def test_a_delete_that_is_given_up_frees_the_number(stage, how):
    await a_delete_given_up_frees_the_number(stage, how)


@pytest.mark.parametrize("how", ["a_delete_refused", "the_number_is_in_use_there"])
async def test_an_undo_that_is_given_up_ends_its_hold(stage, how):
    """The create's switch stays listed on the released allocation."""
    drive, change = await CALLERS["an_undo"](stage), GIVEN_UP[how][0]

    async def _at(step):
        if step == "released":
            await change(stage)
        else:
            assert claim_is_live(await stage.held_until())

    with stage.stopped(_at):
        await drive()
    assert await stage.held_until() is None
    assert await stage.listed() == ([stage.s1], [stage.s1])
    assert stage.vlans == {(stage.s1, stage.vlan)}


@pytest.mark.parametrize("caller", ["a_save", "the_check_of_ended_reservations", "an_undo"])
async def test_a_pass_that_is_cut_off_frees_the_number_by_its_time(caller):
    first = index = 1 if caller == "an_undo" else 0  # from the first step that holds the number
    while await a_cut_off_pass_frees_the_number_by_its_time(HoldStage(Sessions), caller, index):
        index += 1
    assert index == (11 if first else 19)


@pytest.mark.parametrize("caller", [body.__name__ for body in RELEASES])
async def test_a_release_with_no_vlan_to_delete_holds_nothing(stage, caller):
    """The VLAN was on the switches before HERD defined it, so it stays, and the number is free
    with the release."""
    drive, steps = await CALLERS[caller](stage), []
    await stage.alter_n1(created_switch_ids=[])

    async def _at(step):
        steps.append((step, await stage.is_counted()))

    with stage.stopped(_at):
        await drive()
    assert steps == [("released", False)]
    assert await stage.held_until() is None and len(stage.vlans) == 2


@pytest.mark.parametrize("caller", ["a_save", "an_undo"])
async def test_a_pass_slower_than_its_hold_deletes_nothing_more(stage, caller, caplog):
    """The hold's time is over before the delete on a switch is started: nothing is asked of the
    switch any more, and it stays listed."""
    drive = await CALLERS[caller](stage)
    drove = []

    async def _at(step):
        drove.append(step)
        if step == "before the session":
            await stage.end_the_hold()

    with stage.stopped(_at):
        await drive()
    await stage.tick()  # settles the join an undo parked
    assert "before login" not in drove and "before delete_vlan" not in drove
    assert not await stage.is_counted()
    listed, _created = await stage.listed()
    assert sorted(listed) == sorted({s for s, _vlan in stage.vlans}) != []
    assert DELETE_WITHOUT_A_HOLD in caplog.text


@pytest.mark.parametrize("caller", ["a_save", "an_undo"])
@pytest.mark.parametrize("left, driven", [(0, False), (-1, False), (1, True)])
async def test_a_delete_is_driven_only_when_its_hold_outlasts_it(stage, caller, left, driven):
    """What is left of the hold after the login is one call's worst case and `left` minutes: with
    no more than that, the switch is logged out of and stays listed."""
    drive = await CALLERS[caller](stage)
    real, holds, drove = vlan_service.keep_number_held, [], []

    async def _keep(db, va_id, switch_id, hold):
        holds.append(hold)
        return await real(db, va_id, switch_id, hold)

    async def _at(step):
        drove.append(step)
        if step == "after login":
            now = datetime.now(timezone.utc)
            holds[-1].until = now + one_call_margin() + timedelta(minutes=left)
            await stage.alter_n1(number_held_until=holds[-1].until)

    with patch("app.services.wiring_step.keep_number_held", new=_keep), stage.stopped(_at):
        await drive()
    assert ("before delete_vlan" in drove) is driven and "after logout" in drove
    listed, _created = await stage.listed()
    assert bool(listed) is bool(stage.vlans) is not driven
    assert await stage.held_until() is None


async def test_a_delete_that_is_not_sent_leaves_the_next_one_a_renewed_hold(stage):
    """Too little is left after the first login of two: that switch stays listed, and the hold,
    which is not over, is renewed for the delete on the other one."""
    drive = await CALLERS["a_save"](stage)
    real, holds, drove = vlan_service.keep_number_held, [], []

    async def _keep(db, va_id, switch_id, hold):
        holds.append(hold)
        return await real(db, va_id, switch_id, hold)

    async def _at(step):
        drove.append(step)
        if step == "after login" and len(holds) == 1:
            holds[0].until = datetime.now(timezone.utc) + one_call_margin()
            await stage.alter_n1(number_held_until=holds[0].until)

    with patch("app.services.wiring_step.keep_number_held", new=_keep), stage.stopped(_at):
        await drive()
    assert [drove.count(f"before {action}") for action in ("login", "delete_vlan")] == [2, 1]
    listed, created = await stage.listed()
    assert listed == created == [switch for switch, _vlan in stage.vlans]
    assert len(listed) == 1 and await stage.held_until() is None
    async with Sessions() as s:
        runs = (await s.execute(select(ExecutionRun.device_id, ExecutionRun.error))).all()
    assert {str(switch): error for switch, error in runs} == {
        switch: DELETE_WITHOUT_A_HOLD if switch in listed else None
        for switch in (stage.s1, stage.s2)
    }


async def test_each_delete_renews_the_hold(stage):
    """A release with many switches holds its number for one delete's time from each start."""
    drive, left = await CALLERS["a_save"](stage), []

    async def _at(step):
        until = in_utc(await stage.held_until()) - datetime.now(timezone.utc)
        if step == "before login":
            left.append(until)
            async with Sessions() as s:  # four minutes go by
                row = await s.get(VlanAssignment, stage.n1)
                row.number_held_until = in_utc(row.number_held_until) - timedelta(minutes=4)
                await s.commit()

    with stage.stopped(_at):
        await drive()
    assert len(left) == 2
    for got in left:
        assert claim_budget() - timedelta(minutes=1) < got <= claim_budget()


# --- a create of the same number on the switch ---


async def test_a_create_waits_for_the_delete_of_its_number(stage):
    """An ACTIVE allocation of the number lists the switch: its create_vlan is not started on a
    switch the release still deletes from, and is once the deletes are over."""
    drive, answers = await CALLERS["a_save"](stage), []
    s3 = str(uuid.uuid4())

    async def _ask(number, switch):
        scope = {"switch_device_ids": [switch], "defined_switch_ids": [], "created_switch_ids": []}
        va = await stage.new_allocation(number, frozen=False, fabric_id=uuid.uuid4(), **scope)
        async with Sessions() as s:
            step = await start_vlan_create(s, va, switch)
            why = await create_refusal(s, va, switch)
            assert not s.in_transaction()
            await s.delete(await s.get(VlanAssignment, va))
            await s.commit()
        assert (step is None) is (why is not None)
        return why or "started"

    async def _at(step):
        answers.append(
            (
                await _ask(stage.vlan, stage.s1),
                await _ask(stage.vlan, s3),
                await _ask(stage.vlan + 1, stage.s1),
            )
        )

    with stage.stopped(_at):
        await drive()
    assert set(answers) == {(CREATE_WAITS_FOR_A_DELETE, "started", "started")}
    assert await _ask(stage.vlan, stage.s1) == "started"


async def test_a_create_waits_for_each_of_two_released_allocations(stage):
    """Two released allocations of the number are being deleted, each from a switch of its own: a
    create waits on both switches, whichever of the two is read last."""
    other = str(uuid.uuid4())
    for switch in (stage.s1, other):
        await stage.new_allocation(
            stage.vlan,
            fabric_id=uuid.uuid4(),
            status="RELEASED",
            created_switch_ids=[switch],
            number_held_until=claim_until(claim_budget()),
        )
    scope = {"switch_device_ids": [stage.s1, other], "defined_switch_ids": []}
    va = await stage.new_allocation(stage.vlan, frozen=False, created_switch_ids=[], **scope)
    async with Sessions() as s:
        for switch in (stage.s1, other):
            assert await create_refusal(s, va, switch) == CREATE_WAITS_FOR_A_DELETE


async def test_a_create_that_waited_says_so_when_the_delete_is_over_by_then(stage):
    """The reason is asked after the start was refused; with the delete over by then it is still
    the wait, and a later tick tries again."""
    await stage.seed_n1()
    async with Sessions() as s:
        assert await create_refusal(s, stage.n1, stage.s1) is None
        why = await why_not_started(s, "create_vlan", stage.n1, stage.s1)
    assert why == CREATE_WAITS_FOR_A_DELETE


async def test_a_join_whose_create_waits_is_driven_by_a_later_tick(stage):
    """A save's create_vlan meets the delete: the join is recorded with the reason and no
    attempt, and the tick after the delete creates the VLAN and joins the port."""
    await stage.seed_n1()
    await stage.alter_n1(
        status="RELEASED", switch_device_ids=[], number_held_until=claim_until(claim_budget())
    )
    later = await stage.new_allocation(
        stage.vlan, res=stage.a, frozen=False, defined_switch_ids=[], created_switch_ids=[]
    )
    await stage.end_the_hold()  # the save reads its allocation, then the delete's hold is there
    real = vlan_service.hold_active_allocation
    until = claim_until(claim_budget())

    async def _held_by_now(db, va_id):
        await stage.alter_n1(number_held_until=until)
        return await real(db, va_id)

    with patch("app.services.wiring_step.hold_active_allocation", new=_held_by_now):
        assert await stage.save(P1) == []
    (row,) = await stage.rows()
    assert (row.status, row.intended, row.attempts, row.vlan_assignment_id) == (
        "FAILED",
        "ACTIVE",
        0,
        later,
    )
    assert row.last_error == f"create_vlan failed: {CREATE_WAITS_FOR_A_DELETE}"
    await stage.end_the_hold()
    assert await stage.tick(P1) == [("add_to_vlan", P1, stage.vlan)]
    assert await stage.row(row.id) == ("ACTIVE", "ACTIVE", later)


# --- the pool ---


async def test_a_save_gets_the_last_number_once_its_delete_is_over(stage):
    """Two numbers in all: one is in use, the other waits for its delete. A save that needs one is
    refused with the ordinary reason, and the next tick after the delete assigns it."""
    drive = await CALLERS["the_teardown"](stage)
    await stage.new_allocation(stage.vlan + 1, frozen=False)
    later, ended = str(uuid.uuid4()), stage.a
    asked = []

    async def _at(step):
        if step == "before delete_vlan" and not asked:
            asked.append(step)
            stage.a = later
            await stage.save_beside(P3)
            stage.a = ended

    with patch.object(vlan_service, "VLAN_MAX", stage.vlan + 1):
        with stage.stopped(_at):
            await drive()
        stage.a = later
        (row,) = await stage.rows()
        assert row.last_error == vlan_service.NoFreeVlanNumber.row_reason
        assert await stage.tick(P3) == [("add_to_vlan", P3, stage.vlan)]
        assert (await stage.row(row.id))[0] == "ACTIVE"


async def test_a_pass_holds_one_number_at_a_time(stage):
    """A tick that releases many allocations holds the number of the one whose VLAN it deletes."""
    ids = [await stage.new_allocation(100 + n, age=n) for n in range(5)]
    held = []

    async def _at(step):
        now = [va for va in ids if claim_is_live(await stage.held_until(va))]
        held.append(len(now))

    with stage.stopped(_at):
        await stage.tick()
    assert set(held) == {1}
    assert [await stage.held_until(va) for va in ids] == [None] * 5


# --- two passes on one allocation ---


def _released_row(until=None):
    return VlanAssignment(status="RELEASED", number_held_until=until)


def test_a_hold_that_met_no_other_ends_with_its_pass():
    row, hold = _released_row(), NumberHold(None)
    hold.stamp(row)
    first = row.number_held_until
    hold.stamp(row)
    assert row.number_held_until >= first and not hold.shared
    hold.end(row)
    assert row.number_held_until is None


@pytest.mark.parametrize("first_to_end", [0, 1])
@pytest.mark.parametrize("renewed", [False, True])
def test_a_hold_two_passes_share_ends_with_its_time(first_to_end, renewed):
    """Whichever of the two is done first, the other may still be deleting."""
    row, holds = _released_row(), [NumberHold(None), NumberHold(None)]
    holds[0].stamp(row)
    holds[1].stamp(row)
    if renewed:
        holds[0].stamp(row)
    until = row.number_held_until
    for hold in (holds[first_to_end], holds[1 - first_to_end]):
        hold.end(row)
        assert row.number_held_until == until


def test_a_hold_is_later_than_another_pass_s_of_the_same_instant():
    far = claim_until(claim_budget() * 2)
    row, hold = _released_row(far), NumberHold(None)
    hold.stamp(row)
    assert row.number_held_until == far + timedelta(microseconds=1) and hold.shared


def test_a_hold_whose_time_is_over_is_not_shared():
    """A pass that was cut off left its time on the row: the next pass ends its own hold."""
    row, hold = _released_row(datetime.now(timezone.utc) - timedelta(seconds=1)), NumberHold(None)
    hold.stamp(row)
    hold.end(row)
    assert row.number_held_until is None


async def test_an_undo_beside_the_deletes_of_the_release_shares_the_hold(stage):
    """A pass undoes its create while the pass that released the allocation still deletes: the
    number stays held after either is done."""
    drive = await CALLERS["a_save"](stage)
    s3 = str(uuid.uuid4())
    seen = []

    async def _at(step):
        if step == "before delete_vlan" and len(seen) == 6:
            async with Sessions() as s:
                hold = await vlan_service.hold_released_number(s, stage.n1, s3)
                assert hold.shared and await vlan_service.keep_number_held(s, stage.n1, s3, hold)
                await vlan_service.settle_deletes(s, stage.n1, [s3], hold)
        seen.append(await stage.is_counted())

    with stage.stopped(_at):
        await drive()
    assert all(seen) and await stage.is_counted()
    assert await stage.listed() == ([], [])


async def test_an_undo_that_deletes_before_the_release_pass_reads_the_row_shares_the_hold(stage):
    """The undo has taken its hold and started its delete between the release's commit and the
    release pass's own read of the allocation: the number is held after the pass has ended."""
    drive = await CALLERS["a_save"](stage)

    async def _at(step):
        if step == "released":
            async with Sessions() as s:
                hold = await vlan_service.hold_released_number(s, stage.n1, stage.s1)
                assert await vlan_service.keep_number_held(s, stage.n1, stage.s1, hold)

    with stage.stopped(_at):
        await drive()
    assert claim_is_live(await stage.held_until()) and await stage.is_counted()


@pytest.mark.parametrize("own, row", [(None, 60), (-1, 60), (60, -1), (60, None), (60, 60)])
async def test_a_delete_is_started_only_under_an_unbroken_hold(stage, own, row):
    """`own` and `row`: what is left, in seconds, of the pass's last stamp and of the hold on the
    row. A hold another pass took after this one's had ended is not this one's."""
    now = datetime.now(timezone.utc)
    own, row = (None if left is None else now + timedelta(seconds=left) for left in (own, row))
    await stage.seed_n1()
    await stage.alter_n1(status="RELEASED", number_held_until=row)
    async with Sessions() as s:
        kept = await vlan_service.keep_number_held(s, stage.n1, stage.s1, NumberHold(own))
        assert not s.in_transaction()
    assert kept is (own == row)
    if not kept:
        until = await stage.held_until()
        assert until == row or in_utc(until) == row


async def test_a_delete_is_not_started_when_the_hold_ends_before_the_renewal(stage):
    """The hold's time is over between the read under the lock and the renewal's commit."""
    await stage.seed_n1()
    until = claim_until(claim_budget())
    await stage.alter_n1(status="RELEASED", number_held_until=until)
    over = []

    def _is_live(stamp, now=None):
        return claim_is_live(stamp, now) and not (over and stamp == until)

    async with Sessions() as s:
        real = s.commit

        async def _commit():
            await real()
            over.append(True)

        with (
            patch.object(s, "commit", new=_commit),
            patch.object(vlan_service, "claim_is_live", new=_is_live),
        ):
            hold = NumberHold(until)
            assert await vlan_service.keep_number_held(s, stage.n1, stage.s1, hold) is False
    assert over


@pytest.mark.parametrize("status", ["ACTIVE", None])
async def test_no_hold_is_taken_on_an_allocation_that_is_not_released(stage, status):
    await stage.seed_n1()
    va = stage.n1 if status else uuid.uuid4()
    async with Sessions() as s:
        assert await vlan_service.hold_released_number(s, va, stage.s1) is None
        assert not await vlan_service.keep_number_held(s, va, stage.s1, NumberHold(None))
        assert not s.in_transaction()
    assert await stage.held_until() is None


async def test_the_reservation_s_own_number_is_assigned_again_after_its_delete(stage):
    """A's preferred number: its next save takes it once the delete is over, and while the
    delete is under way another number is assigned to A as to anyone."""
    drive = await CALLERS["a_save"](stage)
    during = []

    async def _at(step):
        during.append(await stage.asked_for(stage.a))

    with stage.stopped(_at):
        await drive()
    assert stage.a and set(during) == {stage.vlan + 1}
    assert await stage.asked_for(stage.a) == stage.vlan
    assert await stage.asked_for(reservation_preferring(stage.vlan)) == stage.vlan


# --- the source ---

APP = Path(vlan_service.__file__).parents[1]


def _functions(found) -> set[str]:
    """The functions of the service that hold a node `found` answers True for, innermost."""
    names = set()

    def _walk(node, owner):
        for child in ast.iter_child_nodes(node):
            inner = isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef)
            if found(child):
                names.add(owner)
            _walk(child, child.name if inner else owner)

    for path in APP.rglob("*.py"):
        _walk(ast.parse(path.read_text()), path.stem)
    return names


def _calls(node, name: str) -> bool:
    if not isinstance(node, ast.Call):
        return False
    return name == (node.func.attr if isinstance(node.func, ast.Attribute) else _name(node.func))


def _name(node) -> str | None:
    return node.id if isinstance(node, ast.Name) else None


def _writes_a_number(node) -> bool:
    """A new VlanAssignment, an assignment to an attribute `vlan_id`, or an UPDATE's
    `values(vlan_id=...)`."""
    targets = getattr(node, "targets", None) or [getattr(node, "target", None)]
    stored = isinstance(node, ast.Assign | ast.AugAssign | ast.AnnAssign) and any(
        isinstance(t, ast.Attribute) and t.attr == "vlan_id" for t in targets
    )
    updated = _calls(node, "values") and any(k.arg == "vlan_id" for k in node.keywords)
    return _calls(node, "VlanAssignment") or stored or updated


def test_one_function_assigns_a_number_and_it_asks_what_is_counted():
    assert _functions(_writes_a_number) == {"find_or_assign_allocation"}
    assert _functions(lambda n: _calls(n, "_reachable_active")) == {"find_or_assign_allocation"}
    assert "_reachable_active" in _functions(lambda n: _calls(n, "number_held"))


@pytest.mark.parametrize(
    "action, starter", [("create_vlan", "start_vlan_create"), ("delete_vlan", "start_vlan_delete")]
)
def test_one_function_starts_each_change_of_a_definition(action, starter):
    def _step_for_it(node):
        return _calls(node, "StartedStep") and any(
            isinstance(n, ast.Constant) and n.value == action for n in ast.walk(node)
        )

    assert _functions(_step_for_it) == {starter}


def test_one_function_marks_an_allocation_released():
    def _updates(node):
        return _calls(node, "update") and [_name(a) for a in node.args] == ["VlanAssignment"]

    assert _functions(_updates) == {"release_allocation_if_orphaned"}
