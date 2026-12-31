"""An ended reservation that owes nothing, on both databases (WIRE-RETRY-33): the ways a pass
is cut off before it releases a VLAN allocation, shared by
test_an_ended_reservation_owes_nothing.py (SQLite) and
test_an_ended_reservation_owes_nothing_live_pg.py (PostgreSQL 16).

`CUTS` each leave N1 ACTIVE, on an ended reservation, with no row that names it:

- `removal`: the tick removed the last port and was cut off before it asked about N1;
- `join`: the tick read a pending join, the reservation ended and was torn down, and the tick
  then assigned the join a number and was cut off;
- `settle`: an admin's settle wrote the last row and was cut off before its check.
"""

import functools
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.vlan_assignment import VlanAssignment
from app.schemas.wiring_settle import WiringRowSettleRequest
from app.services import nats_consumer, vlan_service, wiring_retry_service
from app.services.wiring_retry_service import run_wiring_retry_tick
from app.services.wiring_settle import settle_token, settle_wiring_row
from sqlalchemy import select

from tests._held_allocation_stage import P1
from tests._settle_stage import REASON, SettleStage

NIL = uuid.UUID(int=0)
LONG_AGO = datetime(2026, 1, 1, tzinfo=timezone.utc)


class Cut(BaseException):
    """The process ended here: no `except Exception` sees it."""


class EndedStage(SettleStage):
    def __init__(self, sessions, vlan: int = 300):
        super().__init__(sessions, vlan)
        self.stats: dict = {}
        self.deletes: list[tuple[str, int]] = []

    def _execute(self, driver_path, action, context, **kwargs):
        if action == "delete_vlan":
            vlan = (kwargs.get("method_kwargs") or {}).get("vlan_id")
            self.deletes.append((context.get("HERD_device_id"), vlan))
        return super()._execute(driver_path, action, context, **kwargs)

    async def tick(self, *ports) -> list[tuple]:
        async def _tick(reader):
            self.stats = await run_wiring_retry_tick(self.factory(), reader=reader)

        return await self._run(self.wires(*ports), _tick)

    async def new_allocation(self, vlan: int, *, res=None, frozen=True, age: int = 0, **values):
        """An ACTIVE allocation created on S1, of a reservation of its own unless `res`."""
        res = uuid.UUID(res) if res else uuid.uuid4()
        async with self.sessions() as s:
            if frozen is not None:
                await s.merge(ReservationWiringState(reservation_id=res, frozen=frozen))
            va = VlanAssignment(
                **{
                    "reservation_id": res,
                    "fabric_id": self.fabric,
                    "vlan_id": vlan,
                    "switch_device_ids": [self.s1],
                    "defined_switch_ids": [self.s1],
                    "created_switch_ids": [self.s1],
                    "status": "ACTIVE",
                    "created_at": LONG_AGO + timedelta(minutes=age),
                    **values,
                }
            )
            s.add(va)
            await s.commit()
            return va.id

    async def stored(self, va_id) -> tuple[str, list[str]]:
        async with self.sessions() as s:
            va = await s.get(VlanAssignment, va_id)
            return va.status, list(va.defined_switch_ids or [])

    async def l1_rows(self) -> list[tuple]:
        async with self.sessions() as s:
            rows = await s.scalars(
                select(L1ConnectionAssignment)
                .where(L1ConnectionAssignment.reservation_id == uuid.UUID(self.a))
                .order_by(L1ConnectionAssignment.created_at, L1ConnectionAssignment.id)
            )
            return [(r.status, r.intended, r.last_error) for r in rows]

    async def cut_at(self, target, name: str, body, *, after: bool = False) -> None:
        """Run `body()` and end the process where it calls `target.name`: before the call, or
        `after` it."""
        real = getattr(target, name)

        async def _cut(*args, **kwargs):
            if after:
                await real(*args, **kwargs)
            raise Cut

        with patch.object(target, name, _cut):
            try:
                await body()
            except Cut:
                return
        raise AssertionError(f"{name} was never reached")


THE_CHECK = (nats_consumer, "_release_orphaned_allocations")


async def removal(stage: EndedStage) -> None:
    await stage.seed_n1()
    await stage.seed_row(P1, status="FAILED", intended="RELEASED", last_error="boom")
    await stage.end()
    await stage.cut_at(*THE_CHECK, stage.tick)


async def join(stage: EndedStage) -> None:
    rid = await stage.seed_row(P1, status="FAILED", vlan_assignment_id=NIL, last_error="boom")
    real, ended = vlan_service.find_or_assign_allocation, []

    async def _the_end_comes_first(*args, **kwargs):
        if not ended:
            ended.append(True)
            await stage.end()
            await stage_teardown(stage)
        return await real(*args, **kwargs)

    with patch.object(vlan_service, "find_or_assign_allocation", _the_end_comes_first):
        await stage.cut_at(
            wiring_retry_service, "_apply_l2_reservation", functools.partial(stage.tick, P1)
        )
    async with stage.sessions() as s:
        stage.n1 = await s.scalar(
            select(VlanAssignment.id).where(VlanAssignment.reservation_id == uuid.UUID(stage.a))
        )
    assert stage.n1 is not None, "the tick assigned the join no number"
    assert (await stage.row(rid))[0] == "RELEASED"


async def stage_teardown(stage: EndedStage) -> None:
    """The teardown inside a pass that is already running under the stage's stand-ins."""
    from tests._upstream_stub import StubUpstreamReader, always

    reader = StubUpstreamReader(
        devices=stage._device, templates=stage._template, fork_intents=always([])
    )
    await nats_consumer._teardown_from_ledgers(stage.a, reader, stage.factory())


async def settle(stage: EndedStage) -> None:
    await stage.seed_n1()
    rid = await stage.seed_row(
        P1,
        status="FAILED",
        intended="RELEASED",
        last_error=f"recorded hop unresolvable: L2 switch {stage.s1} not found",
    )
    await stage.end()
    token = settle_token("l2", await stage.read("l2", rid))
    body = WiringRowSettleRequest(reason=REASON, settle_token=token)

    async def _settle(reader):
        args = (uuid.UUID(stage.a), "l2", rid, uuid.uuid4(), body, stage.factory())
        await settle_wiring_row(*args, reader=reader)

    await stage.cut_at(*THE_CHECK, functools.partial(stage._run, [], _settle))
    assert (await stage.row(rid))[0] == "RELEASED"


CUTS = {"removal": removal, "join": join, "settle": settle}
