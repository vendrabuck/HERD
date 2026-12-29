"""Random histories of two reservations that wire the same ports one after the other, each
judged after every step (WIRE-L2-9, WIRE-VLAN-4). Shared by
test_a_join_is_recorded_before_it_is_driven.py (SQLite) and
test_a_join_is_recorded_before_it_is_driven_live_pg.py (PostgreSQL 16).

`HistoryStage` is `JoinStage` with the two switches in components of their own until a cable
joins them, reservation A, and reservation E, which takes the ports once A has ended and
prefers A's number. `run(seed)` draws the steps: a fork save of any subset of the ports, a
retry tick, a manual retry, the end of a reservation with its teardown, the end of every
claim (a call still on its thread lands first: a claim outlives its call), a cable between the
components, and which calls the switches refuse. Before a pass it may arm one of `FAULTS`,
or have another pass run to its end while the pass's first add is on the wire.

After every step:

- every number a port is in is named, for that port, by a row that is not RELEASED, and the
  allocation of that row is ACTIVE;
- no `delete_vlan` was driven for a number a port of the switch is in;
- every ACTIVE row's port is in its number;
- a reservation's teardown leaves it no row in the join direction.

At the end both reservations end, the switches answer, and the claims end: no port is in a
number, no row is unsettled, and no allocation is ACTIVE.
"""

import random
import uuid
from contextlib import ExitStack
from unittest.mock import patch

from app.models.l2_port_assignment import L2PortAssignment as Row
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.vlan_assignment import VlanAssignment
from app.services import nats_consumer
from app.services.vlan_service import _derive_vlan_id
from app.services.wiring_retry_service import (
    WiringReservationFrozen,
    reattempt_reservation,
    run_wiring_retry_tick,
)
from sqlalchemy import select

from tests._driver_audit import no_retry_backoff
from tests._held_allocation_stage import P1, P2, P3, reservation_preferring
from tests._started_join_stage import FAULTS, JoinStage
from tests._upstream_stub import StubUpstreamReader

STEPS = ("save", "save", "save", "tick", "tick", "manual", "end", "claims_end", "refuse", "cable")
REFUSALS = ("remove_from_vlan", "add_to_vlan", "login", "*")


class HistoryStage(JoinStage):
    def __init__(self, sessions):
        super().__init__(sessions)
        self.e = reservation_preferring(_derive_vlan_id(self.a))
        self.both = [uuid.UUID(self.a), uuid.UUID(self.e)]
        self.fabrics = {self.s1: uuid.uuid4(), self.s2: uuid.uuid4()}
        self.wired: dict[str, tuple] = {self.a: (), self.e: ()}
        self.ended: set[str] = set()
        self.meanwhile = None
        self.log: list[str] = []

    async def fabric_id(self, switch_id) -> uuid.UUID:
        return self.fabrics.setdefault(str(switch_id), uuid.uuid4())

    # --- the passes ---

    async def _pass(self, body) -> None:
        """`body(reader)` with the stand-ins; an armed `meanwhile` runs during its first add."""
        reader = StubUpstreamReader(
            devices=self._device,
            templates=self._template,
            fork_intents=lambda res: self.wires(*self.wired[str(res)]),
            protected_ports=lambda _device: frozenset(),
        )
        real = nats_consumer._run_driver_with_retry

        async def _call(driver_path, action, *args, **kwargs):
            if action == "add_to_vlan" and self.meanwhile is not None:
                other, self.meanwhile = self.meanwhile, None
                await other()
            return await real(driver_path, action, *args, **kwargs)

        with ExitStack() as stack:
            for target, fake in (
                ("app.services.driver_loader.load_driver", self._load_driver),
                ("app.services.driver_sandbox.execute_driver_method", self._execute),
                ("app.services.vlan_service.fetch_fabric_id", self.fabric_id),
                ("app.services.nats_consumer._run_driver_with_retry", _call),
            ):
                stack.enter_context(patch(target, new=fake))
            stack.enter_context(no_retry_backoff())
            await body(reader)

    async def _save(self, res: str) -> None:
        wires = self.wires(*self.wired[res])
        await self._pass(
            lambda r: nats_consumer._reconcile_l2_memberships(res, wires, r.fresh(), self.factory())
        )

    async def _tick(self) -> None:
        await self._pass(lambda r: run_wiring_retry_tick(self.factory(), reader=r))

    async def _manual(self, res: str) -> None:
        try:
            await self._pass(lambda r: reattempt_reservation(res, self.factory(), reader=r))
        except WiringReservationFrozen:
            pass

    async def _freeze_one(self, res: str) -> None:
        async with self.sessions() as s:
            await s.merge(ReservationWiringState(reservation_id=uuid.UUID(res), frozen=True))
            await s.commit()

    async def _end(self, res: str) -> None:
        """The freeze, then the teardown, applied again until it ends by returning, as a
        redelivered event is."""
        self.ended.add(res)
        self.wired[res] = ()
        await self._freeze_one(res)
        done = []

        async def _teardown():
            await self._pass(
                lambda r: nats_consumer._teardown_from_ledgers(res, r.fresh(), self.factory())
            )
            done.append(True)

        while not done:
            await self.step(f"the teardown of {self.name(res)}", _teardown())
        async with self.sessions() as s:
            joins = await s.scalars(
                select(Row.id).where(
                    Row.reservation_id == uuid.UUID(res),
                    Row.status != "RELEASED",
                    Row.intended == "ACTIVE",
                )
            )
            if joins.all():
                self.broken_rule.append(f"{self.at}: a row still intends a join")

    def name(self, res: str) -> str:
        return "A" if res == self.a else "E"

    # --- the judgments ---

    async def judge(self, name: str) -> None:
        async with self.sessions() as s:
            rows = await s.execute(
                select(
                    Row.switch_device_id,
                    Row.port,
                    Row.status,
                    VlanAssignment.vlan_id,
                    VlanAssignment.status.label("allocation"),
                )
                .join(VlanAssignment, VlanAssignment.id == Row.vlan_assignment_id)
                .where(Row.status != "RELEASED", Row.reservation_id.in_(self.both))
            )
            named = rows.all()
        kept = {
            (str(r.switch_device_id), r.port, r.vlan_id) for r in named if r.allocation == "ACTIVE"
        }
        for member in sorted(self.members - kept):
            self.broken_rule.append(f"{name}: no row on an ACTIVE allocation names {member[1:]}")
        active = {
            (str(r.switch_device_id), r.port, r.vlan_id) for r in named if r.status == "ACTIVE"
        }
        for member in sorted(active - self.members):
            self.broken_rule.append(f"{name}: {member[1:]} is recorded ACTIVE and is not there")

    async def left(self) -> tuple[int, int, int]:
        """(ports in a number, rows not RELEASED, allocations ACTIVE), of both reservations."""
        async with self.sessions() as s:
            rows = await s.scalars(
                select(Row.id).where(Row.status != "RELEASED", Row.reservation_id.in_(self.both))
            )
            held = await s.scalars(
                select(VlanAssignment.id).where(
                    VlanAssignment.status == "ACTIVE", VlanAssignment.reservation_id.in_(self.both)
                )
            )
            return len(self.members), len(rows.all()), len(held.all())

    # --- the history ---

    def _live(self) -> str | None:
        """The reservation that holds the ports now: A, then E, then none."""
        return next((r for r in (self.a, self.e) if r not in self.ended), None)

    def _another_pass(self, rng: random.Random):
        live = self._live()
        choice = rng.choice(["tick", "manual", "save", "end"] if live else ["tick"])
        self.log.append(f"  while the add is on the wire: {choice}")
        if choice == "tick":
            return self._tick
        if choice == "manual":
            return lambda: self._manual(live)
        if choice == "end":
            return lambda: self._end(live)
        self.wired[live] = self._ports(rng)
        return lambda: self._save(live)

    def _ports(self, rng: random.Random) -> tuple:
        ports = [P1, P2, P3, (self.s2, P1), (self.s2, P2)]
        return tuple(rng.sample(ports, rng.randint(0, 3)))

    async def _one_step(self, rng: random.Random) -> None:
        kind, live = rng.choice(STEPS), self._live()
        if kind == "refuse":
            switch = rng.choice((self.s1, self.s2))
            self.refuse = {(switch, rng.choice(REFUSALS))} if rng.random() < 0.6 else set()
            return
        if kind == "cable":
            self.fabrics[self.s2] = self.fabrics[self.s1]
            return
        if kind == "claims_end":
            self.land()
            await self.judge("the late landing")
            return await self.end_claims()
        if live is None and kind != "tick":
            return
        if kind == "end" and rng.random() < 0.6:
            return
        if kind == "save":
            self.wired[live] = self._ports(rng)
        self.fault, self.meanwhile = None, None
        if rng.random() < 0.4:
            self.fault = rng.choice(FAULTS)
            self.fault_port = rng.choice((P1, P2, P3))
        self.log.append(f"{kind} {self.wired.get(live)} fault={self.fault}:{self.fault_port}")
        if rng.random() < 0.3 and kind != "end":
            self.meanwhile = self._another_pass(rng)
        if kind == "end":
            return await self._end(live)
        passes = {"save": self._save, "manual": self._manual}
        await self.step(kind, self._tick() if kind == "tick" else passes[kind](live))

    async def run(self, seed: int, steps: int = 14) -> None:
        rng = random.Random(seed)
        for _ in range(steps):
            await self._one_step(rng)
        self.fault = self.meanwhile = None
        self.refuse = set()
        self.land()
        for res in (self.a, self.e):
            await self._end(res)
        for _ in range(3):
            await self.end_claims()
            await self.step("a later tick", self._tick())
            for res in (self.a, self.e):
                await self.step("a later manual retry", self._manual(res))
