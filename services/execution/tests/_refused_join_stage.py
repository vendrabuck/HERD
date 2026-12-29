"""The staged retry batch in which one pending join finds no free VLAN number, shared by
test_refused_join_leaves_the_batch_going.py (SQLite) and
test_refused_join_leaves_the_batch_going_live_pg.py (PostgreSQL 16), so both run it
through the real retry tick, manual retry, reconcile, and picker (WIRE-RETRY-8).

`RefusedJoinStage` is `HeldStage` with two cabling components, S1's and S2's, and more
reservations. Every number of S1's component is assigned. The L2 ledger's FAILED rows:

- A: a pending join of (S1, P1) that names no allocation, which the picker refuses, and a
  row that owes the removal of (S2, P2) from A's allocation in S2's component;
- B: a row that owes the removal of (S1, P3) from B's allocation in S1's component, and a
  pending join of (S2, P4) that names no allocation;
- C: a row that owes the removal of (S1, P5) from C's allocation in S1's component, which
  D's ACTIVE membership of that port supersedes: D holds C's own number there, on an
  allocation of its own from before the two switches' components were cabled together
  (WIRE-LEDGER-16).

The driver child, the driver load, inventory's reads, the fork intent, and cabling's
fabric lookup are stand-ins; everything from the ledger down is real.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import l2_membership_service, vlan_service
from app.services.vlan_service import VLAN_MAX, VLAN_MIN
from sqlalchemy import insert, select, update

from tests._held_allocation_stage import P1, P2, P3, HeldStage

P4, P5 = "0/0/4", "0/0/5"
NIL = uuid.UUID(int=0)
OLD = datetime(2026, 1, 1, tzinfo=timezone.utc)
# The numbers of S1's component that B and C hold (D holds C's); the filler holds every other
# one.
B_VLAN, C_VLAN = 100, 101
SEEDED_ATTEMPTS = 2
SEEDED_REASON = "add_to_vlan failed: boom"


class RefusedJoinStage(HeldStage):
    def __init__(self, sessions):
        super().__init__(sessions, B_VLAN)
        self.b, self.c, self.d = (str(uuid.uuid4()) for _ in range(3))
        self.filler = uuid.uuid4()
        self.open_fabric = uuid.uuid4()
        # Every membership and delete call as driven, repeats included.
        self.drives: list[tuple] = []
        # What the last tick returned (its stats) or the last manual retry answered.
        self.answer: dict = {}

    async def fabric_id(self, switch_id) -> uuid.UUID:
        return self.open_fabric if str(switch_id) == self.s2 else self.fabric

    def _execute(self, driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        if action in ("add_to_vlan", "remove_from_vlan", "delete_vlan"):
            self.drives.append((action, mk.get("port"), mk.get("vlan_id")))
        return super()._execute(driver_path, action, context, **kwargs)

    # --- the ledger ---

    async def allocation(self, res, vlan: int, switch: str, *, fabric=None) -> uuid.UUID:
        """`fabric`: the fabric id stored with it, when it is not the switch's current one."""
        async with self.sessions() as s:
            va = VlanAssignment(
                reservation_id=uuid.UUID(res),
                fabric_id=fabric or await self.fabric_id(switch),
                vlan_id=vlan,
                switch_device_ids=[switch],
                defined_switch_ids=[switch],
                created_switch_ids=[switch],
                status="ACTIVE",
            )
            s.add(va)
            await s.commit()
            return va.id

    async def failed_row(self, res, switch, port, intended, va=NIL, *, age=0, **values):
        """A FAILED row of `res`, created `age` minutes after the oldest."""
        async with self.sessions() as s:
            row = L2PortAssignment(
                **{
                    "reservation_id": uuid.UUID(res),
                    "switch_device_id": uuid.UUID(switch),
                    "port": port,
                    "vlan_assignment_id": va,
                    "status": "FAILED",
                    "intended": intended,
                    "attempts": SEEDED_ATTEMPTS,
                    "last_error": SEEDED_REASON,
                    "created_at": OLD + timedelta(minutes=age),
                    **values,
                }
            )
            s.add(row)
            await s.commit()
            return row.id

    async def fill_component(self, *, free=()) -> None:
        """An ACTIVE allocation of the filler on every number of S1's component that no
        ACTIVE allocation there has, but `free`."""
        async with self.sessions() as s:
            taken = set(
                await s.scalars(
                    select(VlanAssignment.vlan_id).where(
                        VlanAssignment.fabric_id == self.fabric, VlanAssignment.status == "ACTIVE"
                    )
                )
            )
            await s.execute(
                insert(VlanAssignment),
                [
                    {
                        "id": uuid.uuid4(),
                        "reservation_id": self.filler,
                        "fabric_id": self.fabric,
                        "vlan_id": n,
                        "switch_device_ids": [self.s1],
                        "defined_switch_ids": [],
                        "created_switch_ids": [],
                        "status": "ACTIVE",
                    }
                    for n in range(VLAN_MIN, VLAN_MAX + 1)
                    if n not in taken and n not in free
                ],
            )
            await s.commit()

    async def free_number(self, vlan: int) -> None:
        """The filler's allocation of `vlan` is released."""
        async with self.sessions() as s:
            await s.execute(
                update(VlanAssignment)
                .where(VlanAssignment.reservation_id == self.filler, VlanAssignment.vlan_id == vlan)
                .values(status="RELEASED")
            )
            await s.commit()

    async def seed_batch(self, *, refused_age: int = 0) -> None:
        """The rows of the module docstring; `refused_age` places A's pending join in the
        batch, which is ordered oldest first."""
        self.va_a = await self.allocation(self.a, 200, self.s2)
        self.va_b = await self.allocation(self.b, B_VLAN, self.s1)
        self.va_c = await self.allocation(self.c, C_VLAN, self.s1)
        self.va_d = await self.allocation(self.d, C_VLAN, self.s1, fabric=uuid.uuid4())
        await self.fill_component()
        self.refused = await self.failed_row(self.a, self.s1, P1, "ACTIVE", age=refused_age)
        self.a_owed = await self.failed_row(self.a, self.s2, P2, "RELEASED", self.va_a, age=1)
        self.b_owed = await self.failed_row(self.b, self.s1, P3, "RELEASED", self.va_b, age=2)
        self.b_join = await self.failed_row(self.b, self.s2, P4, "ACTIVE", age=3)
        self.c_owed = await self.failed_row(self.c, self.s1, P5, "RELEASED", self.va_c, age=4)
        self.d_row = await self.failed_row(
            self.d, self.s1, P5, "ACTIVE", self.va_d, status="ACTIVE", attempts=0, last_error=None
        )

    async def seed_refused_join(self, **values) -> None:
        """A's pending join of (S1, P1) alone, in S1's component with no number free."""
        await self.fill_component()
        self.refused = await self.failed_row(self.a, self.s1, P1, "ACTIVE", **values)

    @property
    def wired(self) -> tuple:
        """The ports every reservation's fork wires, for `tick` and `manual_retry`."""
        return ((self.s1, P1), (self.s2, P4))

    async def get(self, row_id) -> L2PortAssignment:
        async with self.sessions() as s:
            return await s.get(L2PortAssignment, row_id, populate_existing=True)

    async def written(self, row_id) -> tuple:
        """(status, intended, attempts, last_error, claimed_until, allocation) of a row."""
        r = await self.get(row_id)
        return (
            r.status,
            r.intended,
            r.attempts,
            r.last_error,
            r.claimed_until,
            r.vlan_assignment_id,
        )

    async def rows_of_port(self, res, switch, port) -> list[uuid.UUID]:
        async with self.sessions() as s:
            return list(
                await s.scalars(
                    select(L2PortAssignment.id).where(
                        L2PortAssignment.reservation_id == uuid.UUID(res),
                        L2PortAssignment.switch_device_id == uuid.UUID(switch),
                        L2PortAssignment.port == port,
                    )
                )
            )

    async def va_status(self, va) -> str:
        async with self.sessions() as s:
            return (await s.get(VlanAssignment, va, populate_existing=True)).status

    async def vlan_of(self, row_id) -> int:
        async with self.sessions() as s:
            row = await s.get(L2PortAssignment, row_id)
            va = await s.get(VlanAssignment, row.vlan_assignment_id)
            assert va.status == "ACTIVE"
            return va.vlan_id

    # --- the passes ---

    async def tick(self, *ports) -> dict:
        """One retry tick, every reservation's fork wiring `ports`; its stats."""
        from app.services.wiring_retry_service import run_wiring_retry_tick

        async def _body(reader):
            self.answer = await run_wiring_retry_tick(self.factory(), reader=reader)

        await self._run(self.wires(*ports), _body)
        return self.answer

    async def at_once(self, *ports, waited_on, manual: bool = False) -> list[dict]:
        """Two retry passes over the batch at once, both past A's refused pick before
        either records it: two replicas' ticks, or a tick beside a manual retry of A.

        The other pass starts when the tick is refused, so the tick's select has let go of
        the rows and the other's SKIP LOCKED select reads all of them. The pass that first
        comes to write the refusal then holds its transaction open until the other is seen
        waiting on a lock (`await waited_on()`, PostgreSQL only) or, were the row not
        locked, has come to its own write as well."""
        from app.services.wiring_retry_service import reattempt_reservation, run_wiring_retry_tick

        tick_refused = asyncio.Event()
        both_refused = asyncio.Barrier(2)
        writes: list[None] = []
        answers: list[dict] = []

        async def _meet(reservation_id, refusal):
            if reservation_id == self.a:
                assert refusal is not None
                tick_refused.set()
                async with asyncio.timeout(30):
                    await both_refused.wait()

        async def _hold(row_id):
            if row_id == self.refused:
                writes.append(None)
                async with asyncio.timeout(30):
                    while len(writes) < 2 and not await waited_on():
                        await asyncio.sleep(0.02)

        async def _body(reader):
            async with asyncio.TaskGroup() as passes:
                tick = passes.create_task(run_wiring_retry_tick(self.factory(), reader=reader))
                async with asyncio.timeout(30):
                    await tick_refused.wait()
                other = passes.create_task(
                    reattempt_reservation(self.a, self.factory(), reader=reader)
                    if manual
                    else run_wiring_retry_tick(self.factory(), reader=reader)
                )
            answers.extend([tick.result(), other.result()])

        with after_each_pick(_meet), before_each_failure_write(_hold):
            await self._run(self.wires(*ports), _body)
        return answers

    async def manual_retry(self, *ports, res: str | None = None) -> dict:
        """The outcome per row id of one manual retry of A (or `res`)."""
        from app.services.wiring_retry_service import reattempt_reservation

        async def _body(reader):
            self.answer = await reattempt_reservation(res or self.a, self.factory(), reader=reader)

        await self._run(self.wires(*ports), _body)
        return {uuid.UUID(o["id"]): o["outcome"] for o in self.answer["results"]}

    # --- what every pass over the batch leaves ---

    async def check_the_rest_of_the_batch(self) -> None:
        """Every row but the refused one is settled, and each allocation the pass emptied
        is RELEASED."""
        for owed in (self.a_owed, self.b_owed, self.c_owed):
            assert (await self.get(owed)).status == "RELEASED"
        for va in (self.va_a, self.va_b, self.va_c):
            assert await self.va_status(va) == "RELEASED"
        assert (await self.get(self.b_join)).status == "ACTIVE"
        assert (await self.get(self.d_row)).status == "ACTIVE"
        assert await self.va_status(self.va_d) == "ACTIVE"


def after_each_pick(hook):
    """Patch the picker so `await hook(reservation_id, refusal)` runs after every pick,
    before its answer (or `refusal`, the exception it raised, else None) goes on."""
    real = vlan_service.find_or_assign_allocation

    async def _pick(db, reservation_id, *args, **kwargs):
        try:
            answer = await real(db, reservation_id, *args, **kwargs)
        except Exception as exc:
            await hook(reservation_id, exc)
            raise
        await hook(reservation_id, None)
        return answer

    return patch.object(vlan_service, "find_or_assign_allocation", new=_pick)


def before_each_failure_write(hook):
    """Patch the L2 failure write so `await hook(row_id)` runs before each one, in the
    transaction its caller opened."""
    real = l2_membership_service.record_l2_failed

    async def _record(*args, **kwargs):
        await hook(kwargs.get("row_id"))
        return await real(*args, **kwargs)

    return patch.object(l2_membership_service, "record_l2_failed", new=_record)


# --- a save that writes the refused row between a tick's refusal and its record of it ---


async def save_that_joins(stage: RefusedJoinStage) -> None:
    await stage.free_number(3000)
    await stage.save(P1)
    assert (await stage.written(stage.refused))[:2] == ("ACTIVE", "ACTIVE")


async def save_whose_join_fails(stage: RefusedJoinStage) -> None:
    await stage.free_number(3000)
    stage.refuse = {(stage.s1, "add_to_vlan")}
    await stage.save(P1)
    stage.refuse = set()
    status, intended, attempts, *_rest = await stage.written(stage.refused)
    assert (status, intended) == ("FAILED", "ACTIVE") and attempts > SEEDED_ATTEMPTS


async def save_that_drops_the_port(stage: RefusedJoinStage) -> None:
    await stage.save()
    assert (await stage.written(stage.refused))[0] == "RELEASED"


SAVES = {
    "joins": save_that_joins,
    "join_fails": save_whose_join_fails,
    "drops_the_port": save_that_drops_the_port,
}


async def tick_overtaken_by(stage: RefusedJoinStage, save) -> None:
    """A tick is refused a number for A's pending join; before it records that, `save`
    writes the row. The row must end as the save left it, and stay the port's only row."""
    left = []

    async def _overtake(_reservation_id, refusal):
        if refusal is not None and not left:
            left.append(None)
            await save(stage)
            left[0] = await stage.written(stage.refused)

    with after_each_pick(_overtake):
        await stage.tick((stage.s1, P1))
    assert left and left[0] is not None, "the tick was not refused"
    assert await stage.written(stage.refused) == left[0]
    assert await stage.rows_of_port(stage.a, stage.s1, P1) == [stage.refused]
