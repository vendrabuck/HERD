"""What keeps a VLAN number counted as in use on a switch: the table of WIRE-VLAN-2 and
WIRE-VLAN-11, and the passes around a joined port whose allocation does not reach its switch.
Shared by test_a_joined_port_keeps_its_number_counted.py (SQLite) and
test_a_joined_port_keeps_its_number_counted_live_pg.py (PostgreSQL 16).

`TABLE` has one line for each state of an allocation of number `N` and of the one row on it:
the allocation's status, whether it reaches switch S1, the row's kind, and the row's switch (S1,
or S3, which no cable joins to S1 or S2). A line says whether the picker counts `N` in S1's
component, and whether a release of another allocation of `N` leaves the VLAN on S1. The picker
is asked with `N` as the preferred number and as the lowest free one.

`JoinedStage` is `ReachStage` with ports that are joined: port P1 of S1 and port P2 of S2 are
members of allocation N1, number `N`, which lists S2 alone. While the cable between the switches
is there N1 reaches S1; `cut()` removes it, and P1 stays joined on N1.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import vlan_service
from app.services.vlan_service import (
    VLAN_MIN,
    FabricResolver,
    find_or_assign_allocation,
    find_superseding_allocation,
)
from app.services.wiring_settle import settle_token, settle_wiring_row
from herd_common import advisory_lock
from sqlalchemy import delete, select, update

from tests._held_allocation_stage import P1, P2, P3, reservation_preferring
from tests._one_pass_stage import APPLIED
from tests._reach_stage import MEMBER, ReachStage

N = 300
S1, S3, NOWHERE = "s1", "s3", None

# (allocation, it reaches S1, row, the row's switch, the picker counts N, a release leaves it)
TABLE = [
    ("ACTIVE", True, "none", NOWHERE, True, True),
    ("ACTIVE", True, "joined", S1, True, True),
    ("ACTIVE", True, "joined", S3, True, True),
    ("ACTIVE", True, "owes_its_removal", S1, True, True),
    ("ACTIVE", True, "owes_its_removal", S3, True, True),
    ("ACTIVE", True, "pending_join", S1, True, True),
    ("ACTIVE", True, "pending_join", S3, True, True),
    ("ACTIVE", True, "settled", S1, True, True),
    ("ACTIVE", True, "settled", S3, True, True),
    ("ACTIVE", False, "none", NOWHERE, False, False),
    ("ACTIVE", False, "joined", S1, True, True),
    ("ACTIVE", False, "joined", S3, False, False),
    ("ACTIVE", False, "owes_its_removal", S1, True, True),
    ("ACTIVE", False, "owes_its_removal", S3, False, False),
    ("ACTIVE", False, "pending_join", S1, False, False),
    ("ACTIVE", False, "pending_join", S3, False, False),
    ("ACTIVE", False, "settled", S1, False, False),
    ("ACTIVE", False, "settled", S3, False, False),
    ("RELEASED", True, "none", NOWHERE, False, False),
    ("RELEASED", True, "joined", S1, True, True),
    ("RELEASED", True, "joined", S3, True, False),
    ("RELEASED", True, "owes_its_removal", S1, True, True),
    ("RELEASED", True, "owes_its_removal", S3, True, False),
    ("RELEASED", True, "pending_join", S1, False, False),
    ("RELEASED", True, "pending_join", S3, False, False),
    ("RELEASED", True, "settled", S1, False, False),
    ("RELEASED", True, "settled", S3, False, False),
    ("RELEASED", False, "none", NOWHERE, False, False),
    ("RELEASED", False, "joined", S1, True, True),
    ("RELEASED", False, "joined", S3, False, False),
    ("RELEASED", False, "owes_its_removal", S1, True, True),
    ("RELEASED", False, "owes_its_removal", S3, False, False),
    ("RELEASED", False, "pending_join", S1, False, False),
    ("RELEASED", False, "pending_join", S3, False, False),
    ("RELEASED", False, "settled", S1, False, False),
    ("RELEASED", False, "settled", S3, False, False),
]
ROWS = {
    "joined": ("ACTIVE", "ACTIVE"),
    "owes_its_removal": ("FAILED", "RELEASED"),
    "pending_join": ("FAILED", "ACTIVE"),
    "settled": ("RELEASED", "RELEASED"),
}
# How an allocation reaches S1: the switch it lists, and whether its stored fabric id is the
# component's.
REACHES = {"by_its_stored_fabric": (None, True), "by_a_switch_it_lists": ("s2", False)}


def line_id(line) -> str:
    status, reaches, row, switch, *_ = line
    return "-".join((status, "reaches" if reaches else "out_of_reach", row, switch or "nowhere"))


class JoinedStage(ReachStage):
    def __init__(self, sessions):
        super().__init__(sessions)
        self.vlan, self.a = N, reservation_preferring(N)
        self.s3 = str(uuid.uuid4())
        self.fabrics[self.s3] = uuid.uuid4()

    def cable(self) -> None:
        """A cable joins S1 and S2, and no other switch to them."""
        self.fabrics[self.s1] = self.fabrics[self.s2] = uuid.uuid4()

    # --- the table ---

    async def put(self, line, *, how: str, vlan: int = N, res: str | None = None) -> uuid.UUID:
        """The allocation and the row of a line, those of reservation `res`; the row's id, or
        the allocation's when the line has no row."""
        status, reaches, row, switch, *_ = line
        listed, stored = REACHES[how] if reaches else ("s3", False)
        async with self.sessions() as s:
            va = VlanAssignment(
                reservation_id=uuid.UUID(res or self.a),
                fabric_id=self.fabrics[self.s1] if stored else uuid.uuid4(),
                vlan_id=vlan,
                switch_device_ids=[getattr(self, listed)] if listed else [],
                defined_switch_ids=[],
                created_switch_ids=[],
                status=status,
            )
            s.add(va)
            await s.commit()
        if row == "none":
            return va.id
        state, intended = ROWS[row]
        return await self.seed_row(
            P1,
            switch=getattr(self, switch),
            status=state,
            intended=intended,
            vlan_assignment_id=va.id,
            reservation_id=uuid.UUID(res or self.a),
        )

    async def clear(self) -> None:
        async with self.sessions() as s:
            for model in (L2PortAssignment, VlanAssignment):
                await s.execute(delete(model))
            await s.commit()

    async def settle_row(self, row_id) -> None:
        async with self.sessions() as s:
            await s.execute(
                update(L2PortAssignment)
                .where(L2PortAssignment.id == row_id)
                .values(status="RELEASED", intended="RELEASED")
            )
            await s.commit()

    def resolver(self) -> FabricResolver:
        return FabricResolver(fetch=self.fabric_id)

    async def assigned(self, res: str, *, switch: str | None = None) -> int:
        """The number the picker answers reservation `res` in the switch's component; the
        allocation it makes is removed again."""
        switch = switch or self.s1
        async with self.sessions() as s:
            before = set(await s.scalars(select(VlanAssignment.id)))
            va_id, number = await find_or_assign_allocation(
                s, res, await self.fabric_id(switch), [switch], self.resolver()
            )
            if va_id not in before:
                await s.execute(delete(VlanAssignment).where(VlanAssignment.id == va_id))
                await s.commit()
        return number

    async def left_by_a_release(self, vlan: int = N) -> bool:
        """Whether a release of another allocation of the number leaves the VLAN on S1."""
        async with self.sessions() as s:
            row = VlanAssignment(id=uuid.uuid4(), vlan_id=vlan)
            found = await find_superseding_allocation(s, row, [self.s1], self.resolver())
        return found is not None

    # --- a port that is joined ---

    async def joined(self, *, cable: bool) -> uuid.UUID:
        """P1 of S1 and P2 of S2 are members of N1, which lists S2 alone; the id of P1's row.
        `cable` False: the cable between the switches is gone since."""
        await self.seed_n1()
        await self.alter(
            self.n1,
            switch_device_ids=[self.s2],
            defined_switch_ids=[self.s2],
            created_switch_ids=[self.s2],
        )
        await self.seed_row(P2, switch=self.s2)
        self.members |= {(self.s2, P2, N), (self.s1, P1, N)}
        if not cable:
            self.cut()
        return await self.seed_row(P1)

    async def save(self, *ports) -> list[tuple]:
        """A fork save that asks for `ports`, through the consumer's handler, and is applied;
        the membership and delete calls it drove."""
        before = len(self.driven)
        assert await self.commit(*ports) == APPLIED
        ops = ("add_to_vlan", "remove_from_vlan", "delete_vlan")
        return [call[1:] for call in self.driven[before:] if call[1] in ops]

    async def allocations(self, res: str) -> list[tuple[int, str]]:
        async with self.sessions() as s:
            rows = await s.execute(
                select(VlanAssignment.vlan_id, VlanAssignment.status)
                .where(VlanAssignment.reservation_id == uuid.UUID(res))
                .order_by(VlanAssignment.created_at, VlanAssignment.id)
            )
            return [tuple(row) for row in rows]

    async def finish_reservation(self) -> None:
        """The reservation of the stage ends, and its wiring is torn down."""
        await self.end()
        await self.teardown_beside()

    async def settle_by_hand(self, row_id) -> dict:
        """An admin settles the row of the ended reservation by hand (WIRE-RETRY-27)."""
        async with self.sessions() as s:
            token = settle_token("l2", await s.get(L2PortAssignment, row_id))
        body = SimpleNamespace(settle_token=token, reason="checked on the switch")
        reservation, admin = uuid.UUID(self.a), uuid.uuid4()
        return await settle_wiring_row(
            reservation, "l2", row_id, admin, body, self.factory(), reader=self._reader()
        )


# --- another writer between the picker's reads ---


def before_the_lock(step):
    """`step()` runs once, after the picker's first read and before it takes the allocation
    lock."""
    real, left = advisory_lock.xact_lock, [step]

    async def _lock(db, key):
        if left:
            await left.pop()()
        return await real(db, key)

    return patch.object(vlan_service.advisory_lock, "xact_lock", new=_lock)


# --- the table, one line of it ---


async def a_line_of_the_table(stage: JoinedStage, line, how: str) -> None:
    """The three questions of a line, then what ends the count: once the row is settled, a line
    whose allocation is not itself in reach and ACTIVE counts for nothing."""
    status, reaches, row, _switch, counted, left = line
    stage.cable() if how == "by_a_switch_it_lists" else stage.cut()
    lowest = reservation_preferring(N + 1)
    for number, asking in ((N, reservation_preferring(N)), (VLAN_MIN, lowest)):
        await stage.clear()
        if number == VLAN_MIN:  # the preferred number is taken, so the lowest free one is next
            await stage.put(TABLE[0], how=how, vlan=N + 1, res=str(uuid.uuid4()))
        owner = str(uuid.uuid4())
        row_id = await stage.put(line, how=how, vlan=number, res=owner)
        assert (await stage.assigned(asking) != number) is counted
        assert await stage.left_by_a_release(number) is left
        if row != "none" and not (status == "ACTIVE" and reaches):
            await stage.settle_row(row_id)
            assert await stage.assigned(asking) == number
            assert not await stage.left_by_a_release(number)


async def a_line_of_the_reservation_s_own(stage: JoinedStage, line, how: str) -> None:
    """The same allocation and row as the asking reservation's own: its number is never kept
    from it."""
    stage.cable() if how == "by_a_switch_it_lists" else stage.cut()
    await stage.clear()
    await stage.put(line, how=how)
    assert await stage.assigned(stage.a) == N


# --- the passes ---


async def a_save_takes_a_number_that_is_not_counted(stage: JoinedStage, *, cable: bool) -> None:
    """P1 is joined on N1, so `N` is counted as in use on S1: an assignment there that prefers it
    passes over it, and a release deletes the VLAN of its own number alone. Once P1 has left
    with its reservation, `N` is not counted any more and is assigned again."""
    p1 = await stage.joined(cable=cable)
    owner, owned = stage.a, (P1, (stage.s2, P2))
    with stage.switches():
        stage.a = later = reservation_preferring(N)
        drove = await stage.save(P3)
        ((number, status),) = await stage.allocations(later)
        assert (number != N, status) == (True, "ACTIVE")
        assert drove == [("add_to_vlan", P3, number)]
        await stage.finish_reservation()
        assert [c[1:] for c in stage.driven if c[1] == "delete_vlan"] == [
            ("delete_vlan", None, number)
        ]
        assert (stage.s1, P1, N) in stage.members
        assert (await stage.row(p1))[0] == "ACTIVE"

        stage.a, stage.wanted = owner, owned
        await stage.finish_reservation()
        assert (await stage.row(p1))[0] == "RELEASED"
        assert (stage.s1, P1, N) not in stage.members

        stage.a = reservation_preferring(N)
        await stage.save(P3)
        assert await stage.allocations(stage.a) == [(N, "ACTIVE")]
    assert stage.broken_rule == []


# How P1 leaves, and how often a delete of the VLAN is asked of a switch from then on: S2's by
# N1's release, S1's by the other allocation's when no port was in it any more.
ENDS = {"by_a_save": 0, "with_the_reservation": 1, "with_both_ports": 2}


async def a_release_beside_a_joined_port(stage: JoinedStage, ends: str) -> None:
    """One reservation. P1 is joined on N1, whose cable to S1 is gone. A save that adds P3 of S1
    gets an allocation of S1's component, of the same number. A save that drops P3 releases that
    allocation, and no delete of the VLAN is asked of S1 while P1 is in it. Then P1 leaves by a
    save or with the reservation, or both ports leave at once with the reservation: no port and
    no row is left on S1, and the number is assigned again."""
    p1 = await stage.joined(cable=False)
    n1_ports = (P1, (stage.s2, P2))
    with stage.switches():
        await stage.save(*n1_ports, P3)
        assert await stage.allocations(stage.a) == [(N, "ACTIVE"), (N, "ACTIVE")]
        if ends != "with_both_ports":
            assert await stage.save(*n1_ports) == [("remove_from_vlan", P3, N)]
            assert sorted(await stage.allocations(stage.a)) == [(N, "ACTIVE"), (N, "RELEASED")]
            assert (await stage.rows())[0][:3] == (*MEMBER, N)
        if ends == "by_a_save":
            assert await stage.save((stage.s2, P2)) == [("remove_from_vlan", P1, N)]
        else:
            await stage.finish_reservation()
            assert await stage.allocations(stage.a) == [(N, "RELEASED"), (N, "RELEASED")]
        assert [c[1] for c in stage.driven].count("delete_vlan") == ENDS[ends]
        assert (await stage.row(p1))[0] == "RELEASED"
        assert not {m for m in stage.members if m[0] == stage.s1}
        assert stage.broken_rule == []
        assert await stage.assigned(reservation_preferring(N)) == N


async def a_release_after_the_port_has_left(stage: JoinedStage) -> None:
    """The control: P1 has left when the other allocation of the number is released, so the
    VLAN is deleted from S1."""
    await stage.joined(cable=False)
    with stage.switches():
        await stage.save(P1, (stage.s2, P2), P3)
        assert await stage.save((stage.s2, P2), P3) == [("remove_from_vlan", P1, N)]
        assert await stage.save((stage.s2, P2)) == [
            ("remove_from_vlan", P3, N),
            ("delete_vlan", None, N),
        ]
    assert stage.broken_rule == []


# Why P1's removal is owed for a while: the switch refuses it, or inventory no longer has the
# switch; and what settles the row then.
OWED_ENDS = {
    "refused_then_retried": "the tick",
    "refused_then_settled_by_hand": "an admin",
    "switch_deleted_then_settled_by_hand": "an admin",
}


async def a_count_that_outlives_the_join(stage: JoinedStage, ends: str) -> None:
    """P1 is joined on N1, whose cable to S1 is gone, and its removal does not succeed at once.
    The number stays counted while the row owes the removal, and is assigned again once the row
    is settled."""
    p1, asking = await stage.joined(cable=False), reservation_preferring(N)
    assert await stage.assigned(asking) != N
    real = stage._device

    async def _deleted(device_id, client=None):
        return None if str(device_id) == stage.s1 else await real(device_id, client)

    with stage.switches():
        if ends == "switch_deleted_then_settled_by_hand":
            stage._device = _deleted
        else:
            stage.refuse.add((stage.s1, "remove_from_vlan"))
        if OWED_ENDS[ends] == "the tick":
            await stage.save((stage.s2, P2))
        else:
            await stage.finish_reservation()
        assert (await stage.row(p1))[:2] == ("FAILED", "RELEASED")
        assert await stage.assigned(asking) != N

        stage.refuse.clear()
        await stage.end_claims()
        if OWED_ENDS[ends] == "the tick":
            await stage.retry()
        else:
            assert (await stage.settle_by_hand(p1))["outcome"] == "settled"
        assert (await stage.row(p1))[0] == "RELEASED"
        assert await stage.assigned(asking) == N
