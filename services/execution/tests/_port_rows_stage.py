"""One reservation whose port holds live membership rows on two of its allocations, shared
by test_l2_steps_act_on_every_row_of_a_port.py (SQLite) and
test_l2_steps_act_on_every_row_of_a_port_live_pg.py (PostgreSQL 16), so both run the same
sequences through the real reconcile, retry tick, teardown, and picker (WIRE-L2-2).

`PortRowsStage` is `MovedJoinStage`: reservation A holds N0, the older allocation, whose
member P2 on S2 stays wired in every save, and N1, in the component of S1. P1 on S1 is the
port with a row on each. After one save without P1 whose removals succeed, P1 has no
`ACTIVE` row, each row's own number was removed once, and a removal that failed is owed on
its own row.
"""

import uuid
from datetime import datetime, timedelta, timezone

from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from sqlalchemy import select

from tests._held_allocation_stage import P1
from tests._moved_join_stage import ACTIVE, OWED, MovedJoinStage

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

    def _execute(self, driver_path, action, context, **kwargs):
        self.sessions_opened += action == "login"
        answer = super()._execute(driver_path, action, context, **kwargs)
        if (action, (kwargs.get("method_kwargs") or {}).get("vlan_id")) in self.refuse_numbers:
            return {"success": False, "output": None, "error": "boom", "duration_ms": 1}
        return answer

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
}
