"""The staged saves of one reservation whose pending join meets a second allocation of the
reservation, shared by test_owed_removal_survives_a_moved_join.py (SQLite) and
test_owed_removal_survives_a_moved_join_live_pg.py (PostgreSQL 16), so both run the same
sequences through the real reconcile, retry tick, teardown, re-drive, and picker
(WIRE-LEDGER-3, WIRE-VLAN-4).

`MovedJoinStage` is `HeldStage` with two cabling components. Reservation A holds N0, the
older allocation, in S2's component, where P2 is a member, and N1 in the component of S1
and S3. `join_components` is the cable that puts all three switches in one component: from
then on A's next join resolves N0, the oldest allocation in reach (WIRE-VLAN-1), also for
a port whose FAILED row names N1.

The invariant: a removal that a membership row owes on N1 is driven, or stays recorded on
a FAILED row naming N1, which keeps N1 ACTIVE and its number assigned.
"""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import l2_membership_service as l2
from app.services.l2_membership_service import JOIN_MOVED_PENDING_REMOVAL
from sqlalchemy import select, update

from tests._held_allocation_stage import P1, P2, HeldStage

ACTIVE = ("ACTIVE", "ACTIVE")
PENDING = ("FAILED", "ACTIVE")
OWED = ("FAILED", "RELEASED")


class MovedJoinStage(HeldStage):
    def __init__(self, sessions, vlan: int, older_vlan: int | None = None):
        super().__init__(sessions, vlan)
        self.older_vlan = vlan - 1 if older_vlan is None else older_vlan
        self.s3 = str(uuid.uuid4())
        self._drivers[self.s3] = str(uuid.uuid4())
        self.older_fabric = uuid.uuid4()
        self.joined = False
        self.n0: uuid.UUID | None = None
        # Every membership and delete call as driven, an in-line retry's repeats included.
        self.drives: list[tuple] = []

    @property
    def far(self) -> tuple[str, str]:
        """P2 on S2, the member that keeps N0 in every save."""
        return (self.s2, P2)

    async def fabric_id(self, switch_id) -> uuid.UUID:
        if self.joined or str(switch_id) == self.s2:
            return self.older_fabric
        return self.fabric

    def join_components(self) -> None:
        self.joined = True

    def _execute(self, driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        if action in ("add_to_vlan", "remove_from_vlan", "delete_vlan"):
            switch = context.get("HERD_device_id")
            self.drives.append((action, switch, mk.get("port"), mk.get("vlan_id")))
        return super()._execute(driver_path, action, context, **kwargs)

    # --- the ledger ---

    async def allocation(self, vlan, fabric, switches, *, status="ACTIVE", created=None):
        async with self.sessions() as s:
            va = VlanAssignment(
                reservation_id=uuid.UUID(self.a),
                fabric_id=fabric,
                vlan_id=vlan,
                switch_device_ids=switches,
                defined_switch_ids=switches,
                created_switch_ids=switches,
                status=status,
                created_at=created or datetime.now(timezone.utc),
            )
            s.add(va)
            await s.commit()
            return va.id

    async def seed(self) -> None:
        """N0 with P2 a member, an hour older than N1; N1 with no member yet."""
        older = datetime.now(timezone.utc) - timedelta(hours=1)
        self.n0 = await self.allocation(
            self.older_vlan, self.older_fabric, [self.s2], created=older
        )
        await self.seed_row(P2, switch=self.s2, vlan_assignment_id=self.n0)
        self.n1 = await self.allocation(self.vlan, self.fabric, [self.s1, self.s3])

    async def rows_of(self, port=P1, switch=None) -> dict[uuid.UUID, L2PortAssignment]:
        """The port's live rows by the allocation each names; one live row per key."""
        async with self.sessions() as s:
            rows = (
                (
                    await s.execute(
                        select(L2PortAssignment).where(
                            L2PortAssignment.reservation_id == uuid.UUID(self.a),
                            L2PortAssignment.switch_device_id == uuid.UUID(switch or self.s1),
                            L2PortAssignment.port == port,
                            L2PortAssignment.status != "RELEASED",
                        )
                    )
                )
                .scalars()
                .all()
            )
        by_allocation = {r.vlan_assignment_id: r for r in rows}
        assert len(by_allocation) == len(rows)
        return by_allocation

    async def state(self, port=P1, switch=None) -> dict[uuid.UUID, tuple[str, str]]:
        rows = await self.rows_of(port, switch)
        return {va: (r.status, r.intended) for va, r in rows.items()}

    async def set_row(self, row_id, **values) -> None:
        async with self.sessions() as s:
            row = await s.get(L2PortAssignment, row_id)
            for name, value in values.items():
                setattr(row, name, value)
            await s.commit()

    async def end_claims(self) -> None:
        """Every drive claim has ended (their stamps are in the past)."""
        async with self.sessions() as s:
            await s.execute(
                update(L2PortAssignment)
                .where(L2PortAssignment.claimed_until.is_not(None))
                .values(claimed_until=datetime(2026, 1, 1, tzinfo=timezone.utc))
            )
            await s.commit()

    async def release_allocation(self, allocation_id) -> None:
        async with self.sessions() as s:
            await s.execute(
                update(VlanAssignment)
                .where(VlanAssignment.id == allocation_id)
                .values(status="RELEASED")
            )
            await s.commit()

    def removals(self, port=P1, switch=None) -> int:
        """How many times the port's removal from N1's number was driven."""
        call = ("remove_from_vlan", switch or self.s1, port, self.vlan)
        return self.drives.count(call)

    async def check_owed_beside(self, join: tuple[str, str]) -> None:
        """P1's row on N1 owes its removal beside `join`, its row on N0; N1 is held."""
        assert await self.state() == {self.n1: OWED, self.n0: join}
        await self.check(held=True)


# --- the sequences ---


async def pending_join_over_an_owed_removal(stage: MovedJoinStage, *, pinned=False):
    """P1 is a member of N1. Save 1 drops it and its removal fails; save 2 puts it back and
    the join fails too (`pinned`: S1's driver package is broken by then), so P1's one row
    is a pending join on N1, the only record of the removal owed there. Answers its id."""
    await stage.seed()
    p1 = await stage.seed_row(P1)
    stage.refuse = {(stage.s1, "*")}
    await stage.save(stage.far)
    assert await stage.state() == {stage.n1: OWED}
    if pinned:
        stage.broken = {stage.s1}
    await stage.save(P1, stage.far)
    assert await stage.row(p1) == ("FAILED", "ACTIVE", stage.n1)
    assert await stage.state() == {stage.n1: PENDING}
    assert stage.removals() == 0
    return p1


# What S1 refuses in the save after the cable: nothing, or one step of the join.
REFUSALS = {
    "nothing": set(),
    "add_to_vlan": {"add_to_vlan"},
    "create_vlan": {"create_vlan"},
    "login": {"login"},
    "every_call": {"*"},
}


async def moved_join_then_the_tick(stage: MovedJoinStage, refusal: str):
    """The cable lands, and save 3 keeps P1, so its join resolves N0. Whatever S1 refuses
    of it, P1's row on N1 owes the removal and the join has its own row on N0. The tick
    then drives that removal once, joins P1 on N0 if it is not yet, and releases N1."""
    p1 = await pending_join_over_an_owed_removal(stage)
    stage.join_components()
    stage.refuse = {(stage.s1, action) for action in REFUSALS[refusal]}
    await stage.save(P1, stage.far)
    await stage.check_owed_beside(ACTIVE if refusal == "nothing" else PENDING)
    assert await stage.row(p1) == (*OWED, stage.n1)
    assert await stage.last_error(p1) == JOIN_MOVED_PENDING_REMOVAL
    assert stage.removals() == 0
    stage.refuse = set()
    await stage.tick(P1, stage.far)
    assert stage.removals() == 1
    assert (await stage.row(p1))[0] == "RELEASED"
    assert await stage.state() == {stage.n0: ACTIVE}
    await stage.check(held=False)
    assert await stage.tick(P1, stage.far) == []


async def moved_join_whose_removal_keeps_failing(stage: MovedJoinStage):
    """S1 joins P1 on N0 and goes on refusing its removal from N1: the row keeps owing it
    through a tick and a save, N1 stays held, and the next tick that S1 answers ends it."""
    await pending_join_over_an_owed_removal(stage)
    stage.join_components()
    stage.refuse = {(stage.s1, "remove_from_vlan")}
    await stage.save(P1, stage.far)
    await stage.check_owed_beside(ACTIVE)
    await stage.tick(P1, stage.far)
    assert stage.removals() > 0
    await stage.save(P1, stage.far)
    await stage.check_owed_beside(ACTIVE)
    stage.refuse = set()
    before = stage.removals()
    await stage.tick(P1, stage.far)
    assert stage.removals() == before + 1
    await stage.check(held=False)


async def moved_join_then_the_reservation_ends(stage: MovedJoinStage):
    """A ends while P1's row on N1 still owes the removal: the teardown removes P1 from N0
    and leaves the owed row to the tick, which removes P1 from N1 and releases N1."""
    await pending_join_over_an_owed_removal(stage)
    stage.join_components()
    stage.refuse = set()
    await stage.save(P1, stage.far)
    await stage.check_owed_beside(ACTIVE)
    await stage.freeze()
    await stage.teardown()
    assert await stage.state() == {stage.n1: OWED}
    await stage.check(held=True)
    await stage.tick()
    assert stage.removals() == 1
    assert await stage.state() == {}
    await stage.check(held=False)


async def the_cable_before_the_failed_re_add(stage: MovedJoinStage):
    """The other order: the cable lands between the failed removal and the failed re-add,
    so the re-add already resolves N0 and records its own row; the owed row is untouched
    by it and by the save after it, and the tick drives it once."""
    await stage.seed()
    p1 = await stage.seed_row(P1)
    stage.refuse = {(stage.s1, "*")}
    await stage.save(stage.far)
    stage.join_components()
    for _ in range(2):
        await stage.save(P1, stage.far)
        await stage.check_owed_beside(PENDING)
        assert await stage.row(p1) == (*OWED, stage.n1)
    stage.refuse = set()
    await stage.tick(P1, stage.far)
    assert stage.removals() == 1
    assert await stage.state() == {stage.n0: ACTIVE}
    await stage.check(held=False)


async def two_switches_each_owing_a_removal(stage: MovedJoinStage):
    """P1 on S1 and P1 on S3 go through the sequence together. S1 answers first: its row
    is settled, and N1 stays held by S3's row until S3 answers."""
    await stage.seed()
    await stage.seed_row(P1)
    await stage.seed_row(P1, switch=stage.s3)
    third = (stage.s3, P1)
    down = {(stage.s1, "*"), (stage.s3, "*")}
    stage.refuse = down
    await stage.save(stage.far)
    await stage.save(P1, third, stage.far)
    stage.join_components()
    await stage.save(P1, third, stage.far)
    for switch in (stage.s1, stage.s3):
        assert await stage.state(switch=switch) == {stage.n1: OWED, stage.n0: PENDING}
    stage.refuse = {(stage.s3, "*")}
    await stage.tick(P1, third, stage.far)
    assert (stage.removals(), stage.removals(switch=stage.s3)) == (1, 0)
    assert await stage.state() == {stage.n0: ACTIVE}
    assert await stage.state(switch=stage.s3) == {stage.n1: OWED, stage.n0: PENDING}
    await stage.check(held=True)
    stage.refuse = set()
    await stage.tick(P1, third, stage.far)
    assert (stage.removals(), stage.removals(switch=stage.s3)) == (1, 1)
    assert await stage.state(switch=stage.s3) == {stage.n0: ACTIVE}
    await stage.check(held=False)


async def pinned_pending_join_once_the_package_is_mended(stage: MovedJoinStage):
    """The re-add failed on a broken driver package, a reason no tick drives. With the
    package mended, the save after the cable joins P1 on N0, and the owed row takes the
    park's reason, so the tick drives its removal."""
    p1 = await pending_join_over_an_owed_removal(stage, pinned=True)
    stage.join_components()
    stage.refuse, stage.broken = set(), set()
    await stage.save(P1, stage.far)
    await stage.check_owed_beside(ACTIVE)
    assert await stage.last_error(p1) == JOIN_MOVED_PENDING_REMOVAL
    await stage.tick(P1, stage.far)
    assert stage.removals() == 1
    await stage.check(held=False)


async def pinned_pending_join_while_the_package_stays_broken(stage: MovedJoinStage):
    """The package is still broken at the save after the cable and at the next tick, which
    records the pinned reason on the owed row: it stays owed, no tick drives it, and the
    admin re-drive of the ended reservation removes P1 once the package is mended."""
    p1 = await pending_join_over_an_owed_removal(stage, pinned=True)
    stage.join_components()
    stage.refuse = set()
    await stage.save(P1, stage.far)
    await stage.check_owed_beside(PENDING)
    assert await stage.tick(P1, stage.far) == []
    await stage.check_owed_beside(PENDING)
    assert await stage.last_error(p1) != JOIN_MOVED_PENDING_REMOVAL
    stage.broken = set()
    assert await stage.tick(P1, stage.far) == []
    await stage.save(P1, stage.far)
    await stage.check_owed_beside(ACTIVE)
    await stage.freeze()
    await stage.teardown()
    assert await stage.tick() == []
    assert await stage.state() == {stage.n1: OWED}
    await stage.check(held=True)
    await stage.redrive()
    assert stage.removals() == 1
    await stage.check(held=False)


SEQUENCES = {
    **{
        f"tick_after_a_save_refused_{name}": (
            lambda stage, name=name: moved_join_then_the_tick(stage, name)
        )
        for name in REFUSALS
    },
    "removal_keeps_failing": moved_join_whose_removal_keeps_failing,
    "the_reservation_ends": moved_join_then_the_reservation_ends,
    "the_cable_first": the_cable_before_the_failed_re_add,
    "two_switches": two_switches_each_owing_a_removal,
    "pinned_then_mended": pinned_pending_join_once_the_package_is_mended,
    "pinned_and_still_broken": pinned_pending_join_while_the_package_stays_broken,
}


# --- a row that changes right after the join read it ---

# What another pass commits on the pending join between the join's read of it and the
# join's next statement: a retry's add recorded ACTIVE on N1, or a save's release of the
# row, which may release N1 too.
CHANGES = ["joined", "released", "released_with_its_allocation"]


def after_the_join_reads_the_row(change):
    """Run `change` once, right after the first `_find_reusable_failed` returns; the list
    holds the allocation that read answered the pending join must be parked on."""
    real, judged = l2._find_reusable_failed, []

    async def read_then_change(*args, **kwargs):
        row, parked_on = await real(*args, **kwargs)
        if not judged:
            judged.append(parked_on)
            await change()
        return row, parked_on

    return patch.object(l2, "_find_reusable_failed", new=read_then_change), judged


async def change_the_pending_join(stage: MovedJoinStage, row_id, change: str) -> None:
    """One of `CHANGES`, committed on sessions of the stage's own."""
    status = "ACTIVE" if change == "joined" else "RELEASED"
    await stage.set_row(row_id, status=status, intended=status, last_error=None)
    if change == "released_with_its_allocation":
        await stage.release_allocation(stage.n1)


async def a_join_whose_pending_join_changed_records_its_own_row(
    stage: MovedJoinStage, change: str, *, frozen: bool
):
    """The join's park matches nothing, so the join goes round and records its own row on
    N0: ACTIVE, or owing its removal on a frozen reservation. The changed row is left as
    the other pass wrote it."""
    p1 = await pending_join_over_an_owed_removal(stage)
    stage.join_components()
    if frozen:
        await stage.freeze()
    patched, judged = after_the_join_reads_the_row(
        lambda: change_the_pending_join(stage, p1, change)
    )
    with patched:
        async with stage.sessions() as s:
            row = await l2.record_l2_membership_active(s, stage.a, stage.n0, stage.s1, P1)
    assert judged == [stage.n1]
    assert row.vlan_assignment_id == stage.n0
    on_n0 = {stage.n0: OWED if frozen else ACTIVE}
    on_n1 = {stage.n1: ACTIVE} if change == "joined" else {}
    assert await stage.state() == on_n0 | on_n1
    status = "ACTIVE" if change == "joined" else "RELEASED"
    assert await stage.row(p1) == (status, status, stage.n1)
