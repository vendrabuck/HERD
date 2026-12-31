"""A fork save that is still running when its reservation is frozen, beside the retry tick's
check of ended reservations and the teardown (WIRE-RETRY-33, issue #2563). Shared by
test_an_ended_reservation_owes_nothing.py (SQLite) and
test_an_ended_reservation_owes_nothing_live_pg.py (PostgreSQL 16).

The check does not take the reservation's pass slot, as the teardown does not. What keeps an
allocation under a running save is the row of the port (WIRE-L2-9), and what keeps the save off
a released one is the freeze and the allocation's status, both asked before each join.

`a_save_beside_the_end` holds the save at one of `STEPS`, freezes the reservation, runs the
tick and the teardown in one of `ORDERS` to their ends, and lets the save go on. `held` steps
have a row naming the allocation, which stays ACTIVE with its number until the port is out.
"""

import asyncio
import uuid
from contextlib import contextmanager
from unittest.mock import patch

from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import l2_join_start, nats_consumer, vlan_service
from sqlalchemy import select

from tests._held_allocation_stage import P1
from tests._one_pass_stage import SAVE, Stop, TwoPassStage

# step: (P1 joined before, the driver call the save is held at, the switch has acted, a row
# names the allocation then)
STEPS = {
    "number_assigned": (False, "resolve", True, False),
    "define_sent": (False, "create_vlan", False, False),
    "define_answered": (False, "create_vlan", True, False),
    "before_the_start": (False, "start", False, False),
    "join_sent": (False, "add_to_vlan", False, True),
    "join_answered": (False, "add_to_vlan", True, True),
    "removal_sent": (True, "remove_from_vlan", False, True),
    "removal_answered": (True, "remove_from_vlan", True, True),
}
ORDERS = {
    "tick_first": ("tick", "teardown"),
    "teardown_first": ("teardown", "tick"),
    "tick_alone": ("tick",),
}


class SaveAtTheEndStage(TwoPassStage):
    """`TwoPassStage` whose switches hold their VLANs too (`defined`), and whose save can be
    held at two steps that are no driver call: `resolve` and `start`."""

    def __init__(self, sessions, vlan: int = 300):
        super().__init__(sessions, vlan)
        self.defined: set[tuple[str, int]] = set()

    def _execute(self, driver_path, action, context, **kwargs):
        answer = super()._execute(driver_path, action, context, **kwargs)
        vlan = (context.get("HERD_device_id"), (kwargs.get("method_kwargs") or {}).get("vlan_id"))
        if action == "create_vlan":
            answer = {**answer, "output": {"result": True, "created": vlan not in self.defined}}
            self.defined.add(vlan)
        if action == "delete_vlan":
            self.defined.discard(vlan)
        return answer

    @contextmanager
    def held_at(self, step: str):
        """The save's stop at `step`."""
        targets = {
            "resolve": (vlan_service, "find_or_assign_allocation"),
            "start": (l2_join_start, "start_l2_join"),
        }
        if step not in targets:
            port = None if step == "create_vlan" else P1
            yield self.on(SAVE, step, port)
            return
        target, name = targets[step]
        stop, real = Stop(), getattr(target, name)

        async def _held(*args, **kwargs):
            answer = await real(*args, **kwargs) if step == "resolve" else None
            stop.reached.set()
            stop.acted.set()
            await asyncio.wait_for(stop.answer.wait(), 20)
            return answer if step == "resolve" else await real(*args, **kwargs)

        with patch.object(target, name, new=_held):
            yield stop

    async def allocations(self) -> list[VlanAssignment]:
        async with self.sessions() as s:
            mine = VlanAssignment.reservation_id == uuid.UUID(self.a)
            return list(await s.scalars(select(VlanAssignment).where(mine)))

    async def torn_down(self) -> None:
        await nats_consumer._teardown_from_ledgers(self.a, self._reader(), self.factory())


async def a_save_beside_the_end(stage: SaveAtTheEndStage, step: str, order: str) -> None:
    joined, at, acted, held = STEPS[step]
    if joined:
        await stage.seed_n1()
        await stage.seed_row(P1)
        stage.members.add((stage.s1, P1, stage.vlan))
        stage.defined = {(s, stage.vlan) for s in (stage.s1, stage.s2)}
    passes = {"tick": stage.retry, "teardown": stage.torn_down}
    with stage.switches(), stage.held_at(at) as stop:
        save = asyncio.create_task(stage.commit(*(() if joined else (P1,))))
        await stop.until_sent()
        if acted and at != "resolve":
            await stop.let_it_act()
        (va,) = await stage.allocations()
        number, before = va.vlan_id, set(stage.members)
        await stage.freeze()
        for name in ORDERS[order]:
            await passes[name]()
        (va,) = await stage.allocations()
        # The teardown drives a member's removal itself, so only the tick alone meets the row.
        if held and (order == "tick_alone" or not joined):
            assert va.status == "ACTIVE", f"released under the save, {before} in {number}"
        if not held:
            assert va.status == "RELEASED"
        stop.let_it_go()
        await save
        drives = [call[1:3] for call in stage.driven if call[0] == SAVE]
        if at in ("resolve", "create_vlan", "start"):
            assert ("add_to_vlan", P1) not in drives, "joined after the freeze"
        if "teardown" not in ORDERS[order]:
            await stage.torn_down()
        await stage.retry()
        await stage.retry()
    async with stage.sessions() as s:
        of_a = L2PortAssignment.reservation_id == uuid.UUID(stage.a)
        rows = {r.status for r in await s.scalars(select(L2PortAssignment).where(of_a))}
    assert rows <= {"RELEASED"}
    assert {va.status for va in await stage.allocations()} == {"RELEASED"}
    assert (stage.members, stage.defined, stage.broken_rule) == (set(), set(), [])
