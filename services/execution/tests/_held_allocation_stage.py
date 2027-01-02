"""The staged saves and retries of one reservation whose ports leave and join again while
a switch refuses its calls, shared by test_allocation_held_while_removal_owed.py (SQLite)
and test_allocation_held_while_removal_owed_live_pg.py (PostgreSQL 16), so both run the
same sequences through the real reconcile, retry tick, teardown, and picker
(WIRE-VLAN-2, WIRE-VLAN-4).

`HeldStage` holds reservation A, two L2 switches in one cabling component, and A's one
allocation N1. The driver child, the driver load, inventory's reads, the fork intent, and
cabling's fabric lookup are stand-ins; everything from the ledger down is real, on the
sessions of the `sessions` maker the suite passes.

`check(...)` is the invariant every step of every sequence is held to: while a FAILED row
of A names N1, N1 is ACTIVE, and a reservation preferring N1's number is assigned another.
"""

import uuid
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.vlan_assignment import VlanAssignment
from app.services.driver_loader import DriverPackageError
from app.services.vlan_service import FabricResolver, _derive_vlan_id, find_or_assign_allocation
from sqlalchemy import select

from tests._driver_audit import no_retry_backoff
from tests._upstream_stub import StubUpstreamReader, always

TEMPLATE = {"id": "tmpl-held", "name": "L2 Template", "sections": []}
MEMBERSHIP_OPS = ("add_to_vlan", "remove_from_vlan", "delete_vlan")
P1, P2, P3 = "0/0/1", "0/0/2", "0/0/3"


def reservation_preferring(vlan_id: int) -> str:
    """A reservation id whose preferred number is `vlan_id`."""
    while True:
        rid = str(uuid.uuid4())
        if _derive_vlan_id(rid) == vlan_id:
            return rid


class HeldStage:
    def __init__(self, sessions, vlan: int):
        self.sessions = sessions
        self.vlan = vlan
        self.a = str(uuid.uuid4())
        self.s1, self.s2 = str(uuid.uuid4()), str(uuid.uuid4())
        self.fabric = uuid.uuid4()
        # (switch, action) pairs whose driver call answers a failure; "*" is every action.
        self.refuse: set[tuple[str, str]] = set()
        # Switches whose driver package cannot be loaded (a pinned reason).
        self.broken: set[str] = set()
        self.n1: uuid.UUID | None = None
        self._calls: list[tuple] = []
        self._drivers = {self.s1: str(uuid.uuid4()), self.s2: str(uuid.uuid4())}

    # --- the ledger ---

    def factory(self):
        sessions = self.sessions

        class _Ctx:
            async def __aenter__(self):
                self._s = sessions()
                return self._s

            async def __aexit__(self, *args):
                await self._s.close()

        return lambda: _Ctx()

    async def seed_n1(self) -> None:
        """N1, ACTIVE, defined and created by HERD on both switches."""
        both = [self.s1, self.s2]
        async with self.sessions() as s:
            va = VlanAssignment(
                reservation_id=uuid.UUID(self.a),
                fabric_id=self.fabric,
                vlan_id=self.vlan,
                switch_device_ids=both,
                defined_switch_ids=both,
                created_switch_ids=both,
                status="ACTIVE",
            )
            s.add(va)
            await s.commit()
            self.n1 = va.id

    async def seed_row(self, port, *, switch=None, status="ACTIVE", intended="ACTIVE", **values):
        async with self.sessions() as s:
            row = L2PortAssignment(
                switch_device_id=uuid.UUID(switch or self.s1),
                port=port,
                status=status,
                intended=intended,
                **{
                    "reservation_id": uuid.UUID(self.a),
                    "vlan_assignment_id": self.n1,
                    "attempts": 0,
                    **values,
                },
            )
            s.add(row)
            await s.commit()
            return row.id

    async def row(self, row_id) -> tuple[str, str, uuid.UUID]:
        async with self.sessions() as s:
            r = await s.get(L2PortAssignment, row_id)
            return r.status, r.intended, r.vlan_assignment_id

    async def last_error(self, row_id) -> str | None:
        async with self.sessions() as s:
            return (await s.get(L2PortAssignment, row_id)).last_error

    async def n1_status(self) -> str:
        async with self.sessions() as s:
            return (await s.get(VlanAssignment, self.n1)).status

    async def freeze(self, **values) -> None:
        async with self.sessions() as s:
            await s.merge(
                ReservationWiringState(reservation_id=uuid.UUID(self.a), frozen=True, **values)
            )
            await s.commit()

    # --- the passes ---

    async def fabric_id(self, switch_id) -> uuid.UUID:
        """Cabling's current fabric id of a switch: one component here."""
        return self.fabric

    def _execute(self, driver_path, action, context, **kwargs):
        switch = context.get("HERD_device_id")
        mk = kwargs.get("method_kwargs") or {}
        call = (action, mk.get("port"), mk.get("vlan_id"))
        if action in MEMBERSHIP_OPS and call not in self._calls:
            self._calls.append(call)
        if self.refuse & {(switch, action), (switch, "*")}:
            return {"success": False, "output": None, "error": "boom", "duration_ms": 1}
        return {"success": True, "output": {"result": True}, "error": None, "duration_ms": 1}

    async def _load_driver(self, db, driver_id, *args):
        if str(driver_id) in {self._drivers[s] for s in self.broken}:
            raise DriverPackageError("broken")
        return "/tmp/driver"

    async def _device(self, device_id, client=None):
        did = str(device_id)
        if did not in self._drivers:
            return {"id": did, "name": "dut", "connection_type": "Server", "field_data": {}}
        return {
            "id": did,
            "name": "L2",
            "template_id": TEMPLATE["id"],
            "driver_id": self._drivers[did],
            "driver_sha256": "sha",
            "driver_filename": "driver.zip",
            "connection_type": "Layer 2 Switch",
            "field_data": {},
        }

    async def _template(self, template_id):
        return TEMPLATE

    def wires(self, *ports) -> list[dict]:
        """One recorded hop per port; a port is a name on S1 or a (switch, name) pair."""
        out = []
        for p in ports:
            switch, name = p if isinstance(p, tuple) else (self.s1, p)
            out.append(
                {
                    "device_a_id": str(uuid.uuid4()),
                    "port_a": "eth0",
                    "device_b_id": switch,
                    "port_b": name,
                    "layer": "L1",
                    "physical_connection_id": None,
                    "edge_key": None,
                }
            )
        return out

    async def _run(self, wires, body) -> list[tuple]:
        """Run `body(reader)` with the stand-ins; the distinct membership and delete
        calls it drove, in their first order."""
        self._calls = []
        reader = StubUpstreamReader(
            devices=self._device, templates=self._template, fork_intents=always(wires)
        )
        with self.stand_ins():
            await body(reader)
        return self._calls

    @contextmanager
    def stand_ins(self):
        """The driver load, the driver child, cabling's fabric lookup, and no backoff."""
        with ExitStack() as stack:
            for target, fake in (
                ("app.services.driver_loader.load_driver", self._load_driver),
                ("app.services.driver_sandbox.execute_driver_method", self._execute),
                ("app.services.vlan_service.fetch_fabric_id", self.fabric_id),
            ):
                stack.enter_context(patch(target, new=fake))
            stack.enter_context(no_retry_backoff())
            yield

    async def save(self, *ports) -> list[tuple]:
        """One fork save whose wiring is `ports`: the full L2 reconcile."""
        from app.services.nats_consumer import _reconcile_l2_memberships

        wires = self.wires(*ports)
        return await self._run(
            wires, lambda r: _reconcile_l2_memberships(self.a, wires, r.fresh(), self.factory())
        )

    async def tick(self, *ports) -> list[tuple]:
        """One background retry tick, the fork's current wiring being `ports`."""
        from app.services.wiring_retry_service import run_wiring_retry_tick

        return await self._run(
            self.wires(*ports), lambda r: run_wiring_retry_tick(self.factory(), reader=r)
        )

    async def manual_retry(self, *ports) -> list[tuple]:
        from app.services.wiring_retry_service import reattempt_reservation

        return await self._run(
            self.wires(*ports), lambda r: reattempt_reservation(self.a, self.factory(), reader=r)
        )

    async def redrive(self) -> list[tuple]:
        from app.services.wiring_retry_service import redrive_pinned_releases

        return await self._run(
            [], lambda r: redrive_pinned_releases(self.a, self.factory(), reader=r)
        )

    async def teardown(self) -> list[tuple]:
        """The reservation's terminal teardown (the caller froze its wiring)."""
        from app.services.nats_consumer import _teardown_from_ledgers

        return await self._run(
            [], lambda r: _teardown_from_ledgers(self.a, r.fresh(), self.factory())
        )

    # --- the picker and the invariant ---

    async def pick(self) -> int:
        """The number a new reservation preferring N1's is assigned in the component."""
        async with self.sessions() as s:
            _va, vlan = await find_or_assign_allocation(
                s,
                reservation_preferring(self.vlan),
                await self.fabric_id(self.s1),
                [self.s1],
                FabricResolver(fetch=self.fabric_id),
            )
        return vlan

    async def check(self, *, held: bool) -> None:
        """`held`: a FAILED row of A names N1 now, so N1 is ACTIVE and its number is not
        assigned. Otherwise no row of A holds it: N1 is RELEASED and the number is."""
        async with self.sessions() as s:
            failed = (
                await s.execute(
                    select(L2PortAssignment.id).where(
                        L2PortAssignment.vlan_assignment_id == self.n1,
                        L2PortAssignment.status == "FAILED",
                    )
                )
            ).all()
        assert bool(failed) is held, "the stage reached another ledger state"
        assert await self.n1_status() == ("ACTIVE" if held else "RELEASED")
        got = await self.pick()
        assert (got != self.vlan) is held, f"assigned {got}, N1's number is {self.vlan}"


# --- the sequences ---


async def failed_re_add_then_another_port_s_removal(stage: HeldStage):
    """One switch, ports P1 and P2 on N1. Save 1 drops both and the removals fail. Save 2
    puts P1 back, and its join fails, so P1's owed row becomes a pending join on N1. The
    tick then removes P2, and P1's join fails again. Answers the id of P1's row."""
    await stage.seed_n1()
    p1, p2 = await stage.seed_row(P1), await stage.seed_row(P2)
    stage.refuse = {(stage.s1, "remove_from_vlan")}
    await stage.save()
    assert await stage.row(p1) == ("FAILED", "RELEASED", stage.n1)
    assert await stage.row(p2) == ("FAILED", "RELEASED", stage.n1)
    stage.refuse = {(stage.s1, "remove_from_vlan"), (stage.s1, "add_to_vlan")}
    await stage.save(P1)
    assert await stage.row(p1) == ("FAILED", "ACTIVE", stage.n1)
    stage.refuse = {(stage.s1, "add_to_vlan")}
    ops = await stage.tick(P1)
    assert ("remove_from_vlan", P2, stage.vlan) in ops
    assert ("delete_vlan", None, stage.vlan) not in ops
    assert (await stage.row(p2))[0] == "RELEASED"
    assert await stage.row(p1) == ("FAILED", "ACTIVE", stage.n1)
    await stage.check(held=True)
    return p1


async def one_switch_then_the_reservation_ends(stage: HeldStage):
    """The sequence above, then A ends with the switch still refusing the removal: P1's
    row owes it on an N1 still ACTIVE. The tick removes P1 once the switch answers, and
    N1 and its number are released."""
    p1 = await failed_re_add_then_another_port_s_removal(stage)
    stage.refuse = {(stage.s1, "remove_from_vlan")}
    await stage.freeze()
    await stage.teardown()
    assert await stage.row(p1) == ("FAILED", "RELEASED", stage.n1)
    await stage.check(held=True)
    stage.refuse = set()
    assert await stage.tick() == [
        ("remove_from_vlan", P1, stage.vlan),
        ("delete_vlan", None, stage.vlan),
    ]
    await stage.check(held=False)


async def two_switches_one_down(stage: HeldStage):
    """S1 refuses every call throughout, S2 answers, and only fork saves run. Save 1 drops
    P1 on S1 and P2 on S2, save 2 puts both back, save 3 keeps P1 and wires P3 on S1 in
    place of P2, so the one successful removal of save 3 is on S2. Then S1 answers again
    and the tick joins P1 and P3 on N1."""
    await stage.seed_n1()
    p1 = await stage.seed_row(P1)
    await stage.seed_row(P2, switch=stage.s2)
    far = (stage.s2, P2)
    stage.refuse = {(stage.s1, "*")}
    await stage.save()
    assert await stage.row(p1) == ("FAILED", "RELEASED", stage.n1)
    await stage.save(P1, far)
    assert await stage.row(p1) == ("FAILED", "ACTIVE", stage.n1)
    assert await stage.save(P1, P3) == [("remove_from_vlan", P2, stage.vlan)]
    assert await stage.row(p1) == ("FAILED", "ACTIVE", stage.n1)
    await stage.check(held=True)
    stage.refuse = set()
    assert sorted(await stage.tick(P1, P3)) == [
        ("add_to_vlan", P1, stage.vlan),
        ("add_to_vlan", P3, stage.vlan),
    ]
    assert await stage.row(p1) == ("ACTIVE", "ACTIVE", stage.n1)


async def one_switch_then_the_switch_answers(stage: HeldStage):
    """The first sequence, then the switch answers while A is live and P1 is intended:
    the tick joins P1 on N1 again, the same row and the same number, and a later save
    that drops P1 removes it from that number and releases N1."""
    p1 = await failed_re_add_then_another_port_s_removal(stage)
    stage.refuse = set()
    assert await stage.tick(P1) == [("add_to_vlan", P1, stage.vlan)]
    assert await stage.row(p1) == ("ACTIVE", "ACTIVE", stage.n1)
    assert await stage.n1_status() == "ACTIVE"
    assert await stage.save() == [
        ("remove_from_vlan", P1, stage.vlan),
        ("delete_vlan", None, stage.vlan),
    ]
    await stage.check(held=False)


async def pinned_re_add_then_the_reservation_ends(stage: HeldStage):
    """P1 on S1, P2 on S2. P1's removal fails; the save that puts P1 back finds S1's
    driver package broken, so P1's owed row becomes a pending join with a pinned reason.
    A ends: P2 is removed, P1's row is left as it is (WIRE-TEARDOWN-6), and N1 stays
    ACTIVE. No tick, manual retry, or re-drive changes that, the package mended or not."""
    from app.services.wiring_retry_service import WiringReservationFrozen

    await stage.seed_n1()
    p1 = await stage.seed_row(P1)
    p2 = await stage.seed_row(P2, switch=stage.s2)
    far = (stage.s2, P2)
    stage.refuse = {(stage.s1, "remove_from_vlan")}
    await stage.save(far)
    assert await stage.row(p1) == ("FAILED", "RELEASED", stage.n1)
    stage.refuse, stage.broken = set(), {stage.s1}
    await stage.save(P1, far)
    assert await stage.row(p1) == ("FAILED", "ACTIVE", stage.n1)
    await stage.freeze()
    assert await stage.teardown() == [("remove_from_vlan", P2, stage.vlan)]
    assert (await stage.row(p2))[0] == "RELEASED"
    await stage.check(held=True)
    stage.broken = set()
    assert await stage.tick() == []
    try:
        await stage.manual_retry()
        raise AssertionError("a frozen reservation with only build rows is refused")
    except WiringReservationFrozen:
        pass
    assert await stage.redrive() == []
    assert await stage.row(p1) == ("FAILED", "ACTIVE", stage.n1)
    await stage.check(held=True)


SEQUENCES = {
    "one_switch_then_the_end": one_switch_then_the_reservation_ends,
    "two_switches_one_down": two_switches_one_down,
    "one_switch_then_it_answers": one_switch_then_the_switch_answers,
    "pinned_re_add_then_the_end": pinned_re_add_then_the_reservation_ends,
}
