"""One reservation whose port holds live membership rows on two of its allocations, shared
by test_l2_steps_act_on_every_row_of_a_port.py (SQLite) and
test_l2_steps_act_on_every_row_of_a_port_live_pg.py (PostgreSQL 16), so both run the same
sequences through the real reconcile, retry tick, teardown, and picker (WIRE-L2-2,
WIRE-L2-8).

`PortRowsStage` is `MovedJoinStage`: reservation A holds N0, the older allocation, whose
member P2 on S2 stays wired in every save, and N1, in the component of S1. P1 on S1 is the
port with a row on each. S1 keeps a port in several numbers at once: `configured` holds the
numbers each port is in, and every pass a stage runs ends in `check_the_ledger`, which
holds the ledger to two invariants of its own: every number a port is configured in has a
row naming it, and an allocation is released only when no row names it.

Two invariants of the steps themselves:

- after one save without P1 whose removals succeed, P1 has no `ACTIVE` row, each row's own
  number was removed once, and a removal that failed is owed on its own row;
- a pending join beside an `ACTIVE` row of P1 on the other allocation is settled by the
  pass that meets it: owed from its own number, or released when P1 holds that number.
"""

import uuid
from datetime import datetime, timedelta, timezone

from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services.l2_membership_service import LANDED_JOIN_PENDING_REMOVAL
from sqlalchemy import select

from tests._held_allocation_stage import P1
from tests._moved_join_stage import ACTIVE, OWED, PENDING, MovedJoinStage

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
# Which of P1's two rows is the older one.
ORDERS = ("n0_first", "n1_first")


class PortRowsStage(MovedJoinStage):
    def __init__(self, sessions, vlan: int, older_vlan: int | None = None):
        super().__init__(sessions, vlan, older_vlan)
        # (action, number) pairs the switch refuses, beside `refuse`.
        self.refuse_numbers: set[tuple[str, int]] = set()
        # Every login and logout, which a pass that has nothing to drive must not make.
        self.sessions_opened = 0
        # The switches as driven: the numbers each (switch, port) is configured in.
        self.configured: dict[tuple[str, str], set[int]] = {}

    def _execute(self, driver_path, action, context, **kwargs):
        self.sessions_opened += action == "login"
        answer = super()._execute(driver_path, action, context, **kwargs)
        called_with = kwargs.get("method_kwargs") or {}
        number = called_with.get("vlan_id")
        if (action, number) in self.refuse_numbers:
            return {"success": False, "output": None, "error": "boom", "duration_ms": 1}
        if answer["success"] and action in ("add_to_vlan", "remove_from_vlan"):
            on_port = self.configured.setdefault(
                (context.get("HERD_device_id"), called_with["port"]), set()
            )
            (on_port.add if action == "add_to_vlan" else on_port.discard)(number)
        return answer

    async def _run(self, wires, body) -> list[tuple]:
        async with self.sessions() as s:
            before = await s.scalars(
                select(VlanAssignment.id).where(VlanAssignment.status == "RELEASED")
            )
            released = set(before)
        calls = await super()._run(wires, body)
        await self.check_the_ledger(released)
        return calls

    async def check_the_ledger(self, released: set[uuid.UUID] = frozenset()) -> None:
        """Every number a port is configured in has a row naming it that is not RELEASED, and
        no such row names an allocation released since `released` was read. Rows of any
        reservation count."""
        async with self.sessions() as s:
            rows = await s.execute(
                select(
                    L2PortAssignment.switch_device_id,
                    L2PortAssignment.port,
                    VlanAssignment.id.label("allocation"),
                    VlanAssignment.vlan_id,
                    VlanAssignment.status,
                )
                .join(VlanAssignment, VlanAssignment.id == L2PortAssignment.vlan_assignment_id)
                .where(L2PortAssignment.status != "RELEASED")
            )
            named = rows.all()
        gone = {row.allocation for row in named if row.status == "RELEASED"}
        assert gone - released == set()
        by_port = {(str(row.switch_device_id), row.port, row.vlan_id) for row in named}
        numbers = {(*key, number) for key, held in self.configured.items() for number in held}
        assert numbers - by_port == set()

    def on_the_port(self) -> set[int]:
        """The numbers P1 is configured in on S1."""
        return self.configured.get((self.s1, P1), set())

    async def another_reservation_joins(self) -> int:
        """Another reservation's join of P1 on S1 is recorded, in a number of its own."""
        number = self.vlan + 500
        async with self.sessions() as s:
            allocation = VlanAssignment(
                reservation_id=uuid.uuid4(),
                fabric_id=uuid.uuid4(),
                vlan_id=number,
                switch_device_ids=[self.s1],
                defined_switch_ids=[self.s1],
                created_switch_ids=[self.s1],
                status="ACTIVE",
            )
            s.add(allocation)
            await s.flush()
            s.add(
                L2PortAssignment(
                    reservation_id=allocation.reservation_id,
                    vlan_assignment_id=allocation.id,
                    switch_device_id=uuid.UUID(self.s1),
                    port=P1,
                    status="ACTIVE",
                    intended="ACTIVE",
                )
            )
            await s.commit()
        self.configured.setdefault((self.s1, P1), set()).add(number)
        return number

    async def a_join_that_landed_beside_the_active_row(self) -> None:
        """P1 is ACTIVE on N0 beside a pending join on N1 whose add landed although its call
        timed out: P1 is configured in both numbers."""
        await self.two_rows(ACTIVE, PENDING, "n0_first")
        self.configured[self.s1, P1] = {self.older_vlan, self.vlan}

    async def check_only(self, numbers: set[int]) -> None:
        """A has no row of P1 left, N1 is RELEASED, and P1 is in `numbers` alone."""
        assert await self.state() == {}
        assert await self.allocation_status(self.n1) == "RELEASED"
        assert self.on_the_port() == numbers

    async def two_rows(self, on_n0, on_n1, order: str, **n1_values) -> tuple[uuid.UUID, uuid.UUID]:
        """Seed P1's rows in the given (status, intended) states; their ids, N0's first."""
        await self.seed()
        self.join_components()
        ages = (T0, T0 + timedelta(minutes=1))
        at_n0, at_n1 = ages if order == "n0_first" else reversed(ages)
        rows = {
            "n0": (on_n0, {"vlan_assignment_id": self.n0, "created_at": at_n0}),
            "n1": (on_n1, {"created_at": at_n1, **n1_values}),
        }
        ids = {}
        # Inserted in the same order as their ages, so an unordered read returns it too.
        for name in ("n0", "n1") if order == "n0_first" else ("n1", "n0"):
            (status, intended), values = rows[name]
            reason = "add_to_vlan failed: boom" if status == "FAILED" else None
            ids[name] = await self.seed_row(
                P1, status=status, intended=intended, **{"last_error": reason, **values}
            )
        return ids["n0"], ids["n1"]

    async def columns(self, row_id) -> tuple:
        async with self.sessions() as s:
            row = await s.execute(
                select(*L2PortAssignment.__table__.c).where(L2PortAssignment.id == row_id)
            )
            return tuple(map(str, row.one()))

    async def allocation_status(self, allocation_id) -> str:
        async with self.sessions() as s:
            return (await s.get(VlanAssignment, allocation_id)).status

    async def allocations(self) -> int:
        """How many allocations A has, whatever their status."""
        async with self.sessions() as s:
            found = await s.execute(
                select(VlanAssignment.id).where(VlanAssignment.reservation_id == uuid.UUID(self.a))
            )
            return len(found.all())

    def port_calls(self) -> list[tuple]:
        """P1's membership calls as driven, in order: (action, number)."""
        return [(d[0], d[3]) for d in self.drives if d[1:3] == (self.s1, P1)]


# --- issue #2203: a save removes every ACTIVE row of a port it drops ---


async def one_save_removes_both(stage: PortRowsStage, order: str):
    """P1 is ACTIVE on N0 and on N1. One save without P1 removes it from both numbers,
    oldest row first, and N1, left with no member, is released."""
    n0_row, n1_row = await stage.two_rows(ACTIVE, ACTIVE, order)
    await stage.save(stage.far)
    numbers = [stage.older_vlan, stage.vlan]
    if order == "n1_first":
        numbers.reverse()
    assert stage.port_calls() == [("remove_from_vlan", n) for n in numbers]
    assert (await stage.row(n0_row))[0] == (await stage.row(n1_row))[0] == "RELEASED"
    assert await stage.state() == {}
    await stage.check(held=False)
    assert await stage.allocation_status(stage.n0) == "ACTIVE"


async def one_of_the_two_removals_fails(stage: PortRowsStage, order: str, failing: str):
    """The switch refuses the removal from one of the two numbers: that row owes it, the
    other row is RELEASED, and the next tick drives the owed one only."""
    rows = dict(zip(("n0", "n1"), await stage.two_rows(ACTIVE, ACTIVE, order), strict=True))
    number = {"n0": stage.older_vlan, "n1": stage.vlan}[failing]
    other = "n1" if failing == "n0" else "n0"
    stage.refuse_numbers = {("remove_from_vlan", number)}
    await stage.save(stage.far)
    assert await stage.row(rows[failing]) == (*OWED, getattr(stage, failing))
    assert (await stage.row(rows[other]))[0] == "RELEASED"
    assert await stage.n1_status() == ("ACTIVE" if failing == "n1" else "RELEASED")
    stage.refuse_numbers = set()
    stage.drives.clear()
    await stage.tick(stage.far)
    assert stage.port_calls() == [("remove_from_vlan", number)]
    assert await stage.state() == {}


# --- issue #2176: a pending join beside an ACTIVE row is settled ---


async def a_save_leaves_no_pending_join_beside_its_join(stage: PortRowsStage):
    """No two writers here. P1 is a member of N1 and a save drops it, but the removal
    fails: N1's row owes it. A cable joins the components, so the next save joins P1 on
    N0, and finds S1's driver package broken: a pending join on N0 with a pinned reason,
    beside the owed row. A save without P1 leaves both, the cable goes, and the package is
    mended. The next save joins P1 on N1, on the row that owed, and settles the pending
    join on N0, which no tick, manual retry, or later save would have driven."""
    await stage.seed()
    n1_row = await stage.seed_row(P1)
    stage.refuse = {(stage.s1, "*")}
    await stage.save(stage.far)
    stage.join_components()
    stage.broken = {stage.s1}
    await stage.save(P1, stage.far)
    pinned = {stage.n1: OWED, stage.n0: PENDING}
    assert await stage.state() == pinned
    await stage.save(stage.far)
    assert await stage.state() == pinned
    stage.joined = False
    stage.refuse, stage.broken = set(), set()
    stage.drives.clear()
    await stage.save(P1, stage.far)
    assert stage.port_calls() == [("add_to_vlan", stage.vlan)]
    assert await stage.row(n1_row) == (*ACTIVE, stage.n1)
    assert await stage.state() == {stage.n1: ACTIVE, stage.n0: OWED}
    stage.drives.clear()
    await stage.tick(P1, stage.far)
    assert stage.port_calls() == [("remove_from_vlan", stage.older_vlan)]
    assert await stage.state() == {stage.n1: ACTIVE}


async def a_save_that_keeps_the_port_settles_its_pending_join(stage: PortRowsStage):
    """The pending join is at the attempts cap, so no tick selects it. A save that changes
    nothing settles it, with no membership call and the ACTIVE row as it was."""
    n0_row, _n1_row = await stage.two_rows(ACTIVE, PENDING, "n0_first", attempts=1_000)
    assert await stage.tick(P1, stage.far) == []
    assert await stage.state() == {stage.n0: ACTIVE, stage.n1: PENDING}
    before = await stage.columns(n0_row)
    await stage.save(P1, stage.far)
    assert stage.port_calls() == []
    assert await stage.columns(n0_row) == before
    await stage.check_owed_beside(ACTIVE)
    await _the_tick_removes_the_settled_join(stage)


async def _the_tick_removes_the_settled_join(stage: PortRowsStage):
    """The owed removal of N1's number is driven once, N1 is released, and the tick after
    it selects nothing and opens no switch session."""
    stage.drives.clear()
    await stage.tick(P1, stage.far)
    assert stage.port_calls() == [("remove_from_vlan", stage.vlan)]
    assert await stage.state() == {stage.n0: ACTIVE}
    await stage.check(held=False)
    opened = stage.sessions_opened
    assert await stage.tick(P1, stage.far) == []
    assert stage.sessions_opened == opened


async def a_tick_settles_the_pending_join_it_selects(stage: PortRowsStage, switch: str):
    """The tick that selects the pending join owes its removal in that tick, with no switch
    session, whatever state the switch is in, and no later tick selects it as a join."""
    n0_row, n1_row = await stage.two_rows(ACTIVE, PENDING, "n0_first", attempts=3)
    if switch == "refuses_every_call":
        stage.refuse = {(stage.s1, "*")}
    elif switch == "package_broken":
        stage.broken = {stage.s1}
    before = await stage.columns(n0_row)
    assert await stage.tick(P1, stage.far) == []
    assert stage.sessions_opened == 0
    await stage.check_owed_beside(ACTIVE)
    assert await stage.last_error(n1_row) == LANDED_JOIN_PENDING_REMOVAL
    assert (await stage.rows_of())[stage.n1].attempts == 0
    assert await stage.columns(n0_row) == before
    stage.refuse, stage.broken = set(), set()
    await _the_tick_removes_the_settled_join(stage)


async def two_pending_joins_and_one_tick(stage: PortRowsStage, order: str):
    """Two pending joins and no ACTIVE row: one tick drives the older one's add; when it
    lands, the same tick settles the other at the gate. The next tick removes that one."""
    await stage.two_rows(PENDING, PENDING, order)
    first, first_number, other, other_number = (
        (stage.n0, stage.older_vlan, stage.n1, stage.vlan)
        if order == "n0_first"
        else (stage.n1, stage.vlan, stage.n0, stage.older_vlan)
    )
    await stage.tick(P1, stage.far)
    assert stage.port_calls() == [("add_to_vlan", first_number)]
    assert await stage.state() == {first: ACTIVE, other: OWED}
    stage.drives.clear()
    await stage.tick(P1, stage.far)
    assert stage.port_calls() == [("remove_from_vlan", other_number)]
    assert await stage.state() == {first: ACTIVE}


async def two_pending_joins_of_which_a_tick_reads_one(stage: PortRowsStage):
    """Another pass holds the second pending join while a tick lands the first one's add,
    so this tick leaves it. The first tick after the hold ends settles it."""
    until = datetime.now(timezone.utc) + timedelta(hours=1)
    _n0_row, n1_row = await stage.two_rows(PENDING, PENDING, "n0_first", claimed_until=until)
    await stage.tick(P1, stage.far)
    assert await stage.state() == {stage.n0: ACTIVE, stage.n1: PENDING}
    await stage.set_row(n1_row, claimed_until=None)
    opened = stage.sessions_opened
    assert await stage.tick(P1, stage.far) == []
    assert stage.sessions_opened == opened
    await stage.check_owed_beside(ACTIVE)
    await _the_tick_removes_the_settled_join(stage)


async def the_two_allocations_hold_one_number(stage: PortRowsStage, by: str):
    """N0 and N1 hold the same number, so P1's ACTIVE row on N0 holds the pending join's
    number: the row is released with no driver call and N1 with it, in the same pass."""
    assert stage.vlan == stage.older_vlan
    n0_row, n1_row = await stage.two_rows(ACTIVE, PENDING, "n0_first")
    before = await stage.columns(n0_row)
    await (stage.tick if by == "tick" else stage.save)(P1, stage.far)
    assert stage.port_calls() == []
    assert (await stage.row(n1_row))[0] == "RELEASED"
    assert await stage.columns(n0_row) == before
    assert await stage.n1_status() == "RELEASED"
    # The number is still P1's through N0, so its definition stays on the switches.
    assert [d for d in stage.drives if d[0] == "delete_vlan"] == []


async def a_settled_join_that_landed(stage: PortRowsStage, then: str):
    """A tick settles a pending join that had landed. The port then leaves, by a save or
    because the reservation ends, and another reservation joins it in a number of its own
    before the next tick: the removal from N1's number is driven all the same."""
    await stage.a_join_that_landed_beside_the_active_row()
    await stage.tick(P1, stage.far)
    if then == "the_reservation_ends":
        await stage.freeze()
        await stage.teardown()
    else:
        await stage.save(stage.far)
        assert await stage.state() == {stage.n1: OWED}
    joined = await stage.another_reservation_joins()
    await stage.tick(stage.far)
    assert stage.port_calls().count(("remove_from_vlan", stage.vlan)) == 1
    await stage.check_only({joined})


async def a_settled_join_whose_removal_is_refused(stage: PortRowsStage, then: str):
    """The switch refuses the removal until no tick drives the row any more. The end of the
    reservation drives it again, with its attempts back at 0: a removal refused there too is
    driven by the tick after it."""
    await stage.a_join_that_landed_beside_the_active_row()
    refused = {("remove_from_vlan", stage.vlan)}
    stage.refuse_numbers = refused
    for _ in range(5):
        await stage.tick(P1, stage.far)
    stage.drives.clear()
    assert await stage.tick(P1, stage.far) == []
    if then == "the_switch_answers":
        stage.refuse_numbers = set()
    await stage.freeze()
    await stage.teardown()
    if then == "the_teardown_is_refused_too":
        assert await stage.state() == {stage.n1: OWED}
        stage.refuse_numbers = set()
        await stage.tick()
    await stage.check_only(set())


async def a_dropped_port_s_landed_join_whose_removal_is_refused(stage: PortRowsStage, then: str):
    """The save that drops the port removes it from N0, and the switch refuses its removal
    from N1. The row goes on owing it, whoever joins the port before the next pass."""
    await stage.a_join_that_landed_beside_the_active_row()
    stage.refuse_numbers = {("remove_from_vlan", stage.vlan)}
    await stage.save(stage.far)
    stage.refuse_numbers = set()
    assert stage.on_the_port() == {stage.vlan}
    if then == "the_reservation_ends":
        await stage.freeze()
        await stage.teardown()
    joined = await stage.another_reservation_joins()
    await stage.tick(stage.far)
    await stage.check_only({joined})


SEQUENCES = {
    **{
        f"both_removed_{order}": (lambda stage, o=order: one_save_removes_both(stage, o))
        for order in ORDERS
    },
    **{
        f"{failing}_removal_fails_{order}": (
            lambda stage, o=order, f=failing: one_of_the_two_removals_fails(stage, o, f)
        )
        for order in ORDERS
        for failing in ("n0", "n1")
    },
    "a_save_joins_beside_a_pinned_one": a_save_leaves_no_pending_join_beside_its_join,
    "a_save_that_keeps_the_port_settles": a_save_that_keeps_the_port_settles_its_pending_join,
    **{
        f"a_tick_settles_switch_{switch}": (
            lambda stage, s=switch: a_tick_settles_the_pending_join_it_selects(stage, s)
        )
        for switch in ("answers", "refuses_every_call", "package_broken")
    },
    **{
        f"two_pending_{order}": (lambda stage, o=order: two_pending_joins_and_one_tick(stage, o))
        for order in ORDERS
    },
    "two_pending_one_held": two_pending_joins_of_which_a_tick_reads_one,
    **{
        f"{name}_then_{then}": (lambda stage, s=sequence, t=then: s(stage, t))
        for name, sequence, ends in (
            (
                "settled_landed_join",
                a_settled_join_that_landed,
                ("the_reservation_ends", "a_save_drops_the_port"),
            ),
            (
                "removal_refused_to_the_cap",
                a_settled_join_whose_removal_is_refused,
                ("the_switch_answers", "the_teardown_is_refused_too"),
            ),
            (
                "dropped_landed_join_refused",
                a_dropped_port_s_landed_join_whose_removal_is_refused,
                ("the_reservation_ends", "a_tick"),
            ),
        )
        for then in ends
    },
}
