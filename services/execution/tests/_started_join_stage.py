"""One reservation's L2 joins, each interrupted at a named point, then every pass that
releases an allocation, with the switches held as sets of (switch, port, VLAN). Shared by
test_a_join_is_recorded_before_it_is_driven.py (SQLite) and
test_a_join_is_recorded_before_it_is_driven_live_pg.py (PostgreSQL 16).

`JoinStage` is `HeldStage` with the switches' own memberships (`members`) and one armed
interruption (`fault`), fired once by the join of `fault_port`:

- `record_refused`: the switch adds the port, and the write that records it meets a
  database error;
- `process_ended`: the switch adds the port, and nothing after the call runs;
- `task_cancelled`: the switch adds the port, and the pass is cancelled in the call;
- `lands_late`: the pass is cancelled in the call, and the driver child adds the port only
  when the test says so (`land`), as a call left on its worker thread may;
- `result_unstored`: the switch adds the port, and the pass ends in the write of the run's
  result;
- `failure_unrecorded`: the switch adds the port and reports a failure, and the write that
  records the failure meets a database error;
- `start_refused`: the write that comes before the call meets a database error.

`judge` is the invariant, asked after every step: the number of every VLAN a port of the
reservation is in is held by an ACTIVE allocation of the reservation, and no `delete_vlan`
was driven for it. `drain` is the other direction: once every claim has ended and the
switch answers, no port is left in a VLAN and no allocation is left ACTIVE.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import execution_service, l2_join_start, l2_membership_service
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from tests._held_allocation_stage import P1, P2, HeldStage

NIL = uuid.UUID(int=0)
PINNED = "recorded hop unresolvable: driver load failed: DriverPackageError"
LONG_AGO = datetime(2026, 1, 1, tzinfo=timezone.utc)
FAULTS = (
    "record_refused",
    "process_ended",
    "task_cancelled",
    "lands_late",
    "result_unstored",
    "failure_unrecorded",
    "start_refused",
)


class ProcessEnded(BaseException):
    """Nothing catches it, and nothing after it is written."""


ENDINGS = (OperationalError, ProcessEnded, asyncio.CancelledError, RuntimeError)


def _database_error() -> OperationalError:
    return OperationalError("UPDATE", {}, Exception("connection lost"))


class JoinStage(HeldStage):
    def __init__(self, sessions, vlan: int = 300):
        super().__init__(sessions, vlan)
        self.members: set[tuple[str, str, int]] = set()
        # A switch model with one access VLAN per port: a join takes the port out of the
        # number it was in. Its removal acts on the number named alone, as docs/DRIVERS.md
        # asks of every driver ("A removal touches only the VLAN it names").
        self.one_access_vlan = False
        self.fault: str | None = None
        self.fault_port = P1
        self.landing: tuple[str, str, int] | None = None
        self.broken_rule: list[str] = []
        self.at = ""

    # --- the switches ---

    def _fires(self, *names: str) -> bool:
        if self.fault not in names:
            return False
        self.fault = None
        return True

    def _execute(self, driver_path, action, context, **kwargs):
        switch = context.get("HERD_device_id")
        mk = kwargs.get("method_kwargs") or {}
        member = (switch, mk.get("port"), mk.get("vlan_id"))
        if action == "add_to_vlan" and member[1] == self.fault_port:
            if self._fires("lands_late"):
                self.landing = member
                raise asyncio.CancelledError
            if self.fault in ("process_ended", "task_cancelled"):
                ended = self._fires("process_ended")
                self.fault = None
                self.members.add(member)
                raise ProcessEnded if ended else asyncio.CancelledError
            if self.fault == "failure_unrecorded":
                self.members.add(member)
                return {"success": False, "output": None, "error": "timed out", "duration_ms": 1}
        answer = super()._execute(driver_path, action, context, **kwargs)
        if answer["success"]:
            if action == "create_vlan":
                return {**answer, "output": {"result": True, "created": True}}
            if action == "add_to_vlan":
                if self.one_access_vlan:
                    self.members = {m for m in self.members if m[:2] != member[:2]}
                self.members.add(member)
            if action == "remove_from_vlan":
                self.members.discard(member)
            if action == "delete_vlan" and any(
                (m[0], m[2]) == (switch, member[2]) for m in self.members
            ):
                self.broken_rule.append(f"{self.at}: delete_vlan {member[2]} on a VLAN with a port")
        return answer

    def land(self) -> None:
        """The driver child of a cancelled call ends now."""
        if self.landing is not None:
            self.members.add(self.landing)
            self.landing = None

    # --- the writes that fail ---

    def _failing(self, real, fault: str, port_at: int, error=_database_error):
        async def _write(db, *args, **kwargs):
            if args[port_at] == self.fault_port and self._fires(fault):
                await db.rollback()
                raise error()
            return await real(db, *args, **kwargs)

        return _write

    def _writes(self):
        ledger = l2_membership_service
        real_store = execution_service.store_run_result

        async def _store(db, run, status, **fields):
            joined = (run.action, run.port_a) == ("add_to_vlan", self.fault_port)
            if joined and self._fires("result_unstored"):
                raise ProcessEnded
            return await real_store(db, run, status, **fields)

        return [
            patch.object(execution_service, "store_run_result", new=_store),
            patch.object(
                ledger,
                "record_l2_membership_active",
                new=self._failing(ledger.record_l2_membership_active, "record_refused", 3),
            ),
            patch.object(
                ledger,
                "record_l2_failed",
                new=self._failing(ledger.record_l2_failed, "failure_unrecorded", 3),
            ),
            patch.object(
                l2_join_start,
                "start_l2_join",
                new=self._failing(l2_join_start.start_l2_join, "start_refused", 3),
            ),
        ]

    # --- the steps ---

    async def step(self, name: str, call) -> None:
        """Await one pass, whatever ends it, then judge."""
        self.at = name
        fakes = self._writes()
        for fake in fakes:
            fake.start()
        try:
            await call
        except ENDINGS:
            pass
        finally:
            for fake in reversed(fakes):
                fake.stop()
        await self.judge(name)

    async def judge(self, name: str) -> None:
        async with self.sessions() as s:
            held = set(
                await s.scalars(
                    select(VlanAssignment.vlan_id).where(
                        VlanAssignment.reservation_id == uuid.UUID(self.a),
                        VlanAssignment.status == "ACTIVE",
                    )
                )
            )
        for _switch, port, vlan in sorted(self.members):
            if vlan not in held:
                self.broken_rule.append(f"{name}: {port} is in VLAN {vlan}, held by no allocation")

    async def end_claims(self) -> None:
        async with self.sessions() as s:
            await s.execute(
                update(L2PortAssignment)
                .where(L2PortAssignment.claimed_until.is_not(None))
                .values(claimed_until=LONG_AGO)
            )
            await s.commit()

    async def allocation(self, vlan: int, status="ACTIVE", *, apart=False) -> uuid.UUID:
        """Another allocation of the reservation, younger than N1, defined and created on S1;
        `apart`: stored with a fabric id of its own."""
        async with self.sessions() as s:
            va = VlanAssignment(
                reservation_id=uuid.UUID(self.a),
                fabric_id=uuid.uuid4() if apart else self.fabric,
                vlan_id=vlan,
                switch_device_ids=[self.s1],
                defined_switch_ids=[self.s1],
                created_switch_ids=[self.s1],
                status=status,
                created_at=datetime.now(timezone.utc) + timedelta(minutes=1),
            )
            s.add(va)
            await s.commit()
            return va.id

    async def rows_of(self, port: str) -> list[tuple[str, str, uuid.UUID]]:
        """The port's rows that are not RELEASED, oldest first."""
        async with self.sessions() as s:
            rows = await s.execute(
                select(
                    L2PortAssignment.status,
                    L2PortAssignment.intended,
                    L2PortAssignment.vlan_assignment_id,
                )
                .where(
                    L2PortAssignment.reservation_id == uuid.UUID(self.a),
                    L2PortAssignment.port == port,
                    L2PortAssignment.status != "RELEASED",
                )
                .order_by(L2PortAssignment.created_at, L2PortAssignment.id)
            )
            return [tuple(r) for r in rows]

    async def active_numbers(self) -> list[int]:
        async with self.sessions() as s:
            return sorted(
                await s.scalars(
                    select(VlanAssignment.vlan_id).where(
                        VlanAssignment.reservation_id == uuid.UUID(self.a),
                        VlanAssignment.status == "ACTIVE",
                    )
                )
            )

    async def end(self) -> None:
        """The reservation ends: its wiring is frozen before the teardown (WIRE-FREEZE-1)."""
        await self.freeze()

    async def drain(self, *, ticks: int = 3) -> None:
        """Every claim has ended and the switch answers: the ticks finish what is owed."""
        self.refuse = set()
        self.land()
        await self.end_claims()
        for _ in range(ticks):
            await self.step("a later tick", self.tick())
            await self.end_claims()


# --- how a join comes to number 300, with P2 an ordinary member of it ---


async def _member(stage: JoinStage) -> None:
    await stage.seed_n1()
    await stage.seed_row(P2)
    stage.members.add((stage.s1, P2, stage.vlan))


async def first_join(stage):
    await _member(stage)
    return stage.save(P1, P2)


async def retry_from_a_released_allocation(stage):
    await _member(stage)
    va = await stage.allocation(400, "RELEASED")
    await stage.seed_row(P1, status="FAILED", vlan_assignment_id=va, last_error="boom")
    return stage.tick(P1, P2)


async def retry_from_no_allocation(stage):
    await _member(stage)
    await stage.seed_row(P1, status="FAILED", vlan_assignment_id=NIL, last_error="boom")
    return stage.tick(P1, P2)


async def save_beside_a_pinned_row(stage):
    """The port's row names another ACTIVE allocation, 401, with a pinned reason."""
    await _member(stage)
    va = await stage.allocation(401)
    await stage.seed_row(P1, status="FAILED", vlan_assignment_id=va, last_error=PINNED)
    return stage.save(P1, P2)


async def retry_on_its_own_allocation(stage):
    await _member(stage)
    await stage.seed_row(P1, status="FAILED", last_error="boom")
    return stage.tick(P1, P2)


JOINS = {
    f.__name__: f
    for f in (
        first_join,
        retry_from_a_released_allocation,
        retry_from_no_allocation,
        save_beside_a_pinned_row,
        retry_on_its_own_allocation,
    )
}


# --- the passes that release an allocation ---


async def by_the_teardown(stage):
    await stage.end()
    await stage.step("teardown", stage.teardown())


async def by_the_tick(stage):
    """The teardown's removals are refused, so the tick drives them."""
    stage.refuse = {(stage.s1, "remove_from_vlan")}
    await by_the_teardown(stage)
    stage.refuse = set()
    await stage.step("tick", stage.tick())


async def by_a_save(stage):
    await stage.step("a save without the ports", stage.save())


PASSES = {f.__name__: f for f in (by_the_teardown, by_the_tick, by_a_save)}


async def interrupted_join_then_a_release(stage: JoinStage, join: str, fault: str, name: str):
    """One combination: P1's join, interrupted, then the pass, then the claims' end."""
    call = await JOINS[join](stage)
    stage.fault = fault
    await stage.step("the join", call)
    stage.fault = None
    if fault != "lands_late":
        await stage.end_claims()
    await PASSES[name](stage)
    stage.land()
    await stage.judge("the late landing")
    await stage.drain()
