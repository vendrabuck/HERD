"""A fork save that needs a VLAN number where none is free, shared by
test_a_refused_number_stops_only_its_own_joins.py (SQLite) and its live-PostgreSQL twin
(WIRE-VLAN-3).

`RefusedSaveStage` is `RefusedJoinStage` with up to three cabling components, any of them
full, the first with two switches, and a Layer 3 switch beside them. A save comes in as the
event the consumer receives, through `process_reservation_message` and
`handle_wiring_changed`, so what is stamped, acknowledged, and dead-lettered is the real
code's answer. The upstream reads, cabling's fabric lookup, and the driver child are
stand-ins; the ledgers, the picker, and every pass are real.
"""

import json
import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.route_assignment import RouteAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import vlan_service
from sqlalchemy import insert, select

from tests._refused_join_stage import RefusedJoinStage
from tests._upstream_stub import always

ROUTE = {"destination": "10.0.0.0/24", "next_hop": "192.168.1.1", "interface": "eth0"}
REASON = "no free VLAN number in the switch's cabling component"


class RefusedSaveStage(RefusedJoinStage):
    def __init__(self, sessions):
        super().__init__(sessions)
        self.s1b, self.s3, self.l3 = (str(uuid.uuid4()) for _ in range(3))
        self._drivers |= {s: str(uuid.uuid4()) for s in (self.s1b, self.s3, self.l3)}
        self.third_fabric = uuid.uuid4()
        # The switches of each component; the ones of a component share its fabric.
        self.components = [(self.s1, self.s1b), (self.s2,), (self.s3,)]
        self.version = 0
        self.dead_letters: list[bytes] = []
        self.l3_calls: list[str] = []
        # Pairs of switches the fork also wires to each other.
        self.trunks: list[tuple[str, str]] = []
        self.defined_on: set[str] = set()
        # Every add and removal as driven: (action, switch, port, number).
        self.membership_calls: list[tuple] = []

    async def fabric_id(self, switch_id) -> uuid.UUID:
        if str(switch_id) == self.s3:
            return self.third_fabric
        return await super().fabric_id(switch_id)

    def wires(self, *ports) -> list[dict]:
        trunks = [
            {**super(RefusedSaveStage, self).wires((b, "0/9/9"))[0], "device_a_id": a}
            for a, b in self.trunks
        ]
        return super().wires(*ports) + trunks

    async def _device(self, device_id, client=None):
        device = await super()._device(device_id, client)
        if str(device_id) == self.l3:
            device["connection_type"] = "Layer 3 Switch"
        return device

    def _execute(self, driver_path, action, context, **kwargs):
        switch, mk = context.get("HERD_device_id"), kwargs.get("method_kwargs") or {}
        if action in ("add_to_vlan", "remove_from_vlan"):
            self.membership_calls.append((action, switch, mk.get("port"), mk.get("vlan_id")))
        if action == "create_vlan":
            self.defined_on.add(switch)
        if switch == self.l3 and action not in ("login", "logout"):
            self.l3_calls.append(action)
        return super()._execute(driver_path, action, context, **kwargs)

    # --- the ledger ---

    async def fill(self, switch: str) -> None:
        """An ACTIVE allocation of the filler on every number no ACTIVE allocation of the
        switch's component has."""
        fabric = await self.fabric_id(switch)
        numbers = range(vlan_service.VLAN_MIN, vlan_service.VLAN_MAX + 1)
        async with self.sessions() as s:
            taken = set(
                await s.scalars(
                    select(VlanAssignment.vlan_id).where(
                        VlanAssignment.fabric_id == fabric, VlanAssignment.status == "ACTIVE"
                    )
                )
            )
            rows = [
                {
                    "id": uuid.uuid4(),
                    "reservation_id": self.filler,
                    "fabric_id": fabric,
                    "vlan_id": n,
                    "switch_device_ids": [switch],
                    "defined_switch_ids": [],
                    "created_switch_ids": [],
                    "status": "ACTIVE",
                }
                for n in numbers
                if n not in taken
            ]
            if rows:
                await s.execute(insert(VlanAssignment), rows)
            await s.commit()

    async def member(self, switch: str, port: str, va: uuid.UUID) -> uuid.UUID:
        return await self.failed_row(
            self.a, switch, port, "ACTIVE", va, status="ACTIVE", attempts=0, last_error=None
        )

    async def live_rows(self) -> dict[tuple[str, str], list[tuple]]:
        """A's rows that are not RELEASED, oldest first, by (switch, port): each
        (status, intended, reason, attempts, claimed_until, allocation)."""
        out: dict[tuple[str, str], list[tuple]] = {}
        async with self.sessions() as s:
            rows = await s.scalars(
                select(L2PortAssignment)
                .where(
                    L2PortAssignment.reservation_id == uuid.UUID(self.a),
                    L2PortAssignment.status != "RELEASED",
                )
                .order_by(L2PortAssignment.created_at, L2PortAssignment.id)
            )
            for r in rows:
                out.setdefault((str(r.switch_device_id), r.port), []).append(
                    (
                        r.status,
                        r.intended,
                        r.last_error,
                        r.attempts,
                        r.claimed_until,
                        r.vlan_assignment_id,
                    )
                )
        return out

    async def stamped(self) -> int | None:
        async with self.sessions() as s:
            state = await s.get(ReservationWiringState, uuid.UUID(self.a), populate_existing=True)
            return state.last_applied_fork_version if state is not None else None

    async def routed(self) -> set[str]:
        """The Layer 3 switches A holds an ACTIVE pin on."""
        async with self.sessions() as s:
            pins = await s.scalars(
                select(RouteAssignment.device_id).where(
                    RouteAssignment.reservation_id == uuid.UUID(self.a),
                    RouteAssignment.status == "ACTIVE",
                )
            )
            return {str(p) for p in pins}

    # --- the event ---

    async def event(self, *ports, routed: bool = False, delivery: int = 1) -> str:
        """One delivery of the wiring_changed event of a new fork version whose wiring is
        `ports`, and the Layer 3 switch when `routed`: "ack", "nak", or "dlq"."""
        from app.services import nats_consumer

        self.version += delivery == 1
        wires = self.wires(*ports, *([(self.l3, "ge-0/0/1")] if routed else []))
        event = {
            "event": "reservation.wiring_changed",
            "event_id": str(uuid.uuid4()),
            "reservation_id": self.a,
            "fork_version": self.version,
        }
        msg = SimpleNamespace(
            data=json.dumps(event).encode(),
            metadata=SimpleNamespace(num_delivered=delivery),
            ack=AsyncMock(),
            nak=AsyncMock(),
        )
        config = {"id": "cfg-1", "config": {"routes": [ROUTE]}}

        async def _dead_letter(_js, payload):
            self.dead_letters.append(payload)

        async def _body(reader):
            reader = reader.replace(latest_configs=always(config))
            self.reader = reader

            async def _handler(data, sessions, dedupe_key):
                await nats_consumer.handle_wiring_changed(data, sessions, dedupe_key, reader=reader)

            with ExitStack() as stack:
                for name, fake in (
                    ("_verify_reservation_event", AsyncMock(return_value=None)),
                    ("_publish_to_dlq", _dead_letter),
                ):
                    stack.enter_context(patch.object(nats_consumer, name, new=fake))
                self.answer = await nats_consumer.process_reservation_message(
                    msg, None, _handler, self.factory()
                )

        await self._run(wires, _body)
        return self.answer
