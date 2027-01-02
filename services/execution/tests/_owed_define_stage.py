"""A reservation whose traffic crosses a switch that does not get its VLAN (WIRE-VLAN-15).
Shared by test_an_owed_vlan_is_created_without_a_save.py (SQLite) and
test_an_owed_vlan_is_created_without_a_save_live_pg.py (PostgreSQL 16).

`PathStage` is `HoldStage` with two switches more: reservation A has a port on S1 and one on S2,
and the recorded hops between them cross T1, or T1 and T2, on which A has no port. `vlans` is what
the switches hold. `asked` is every create_vlan call's session in order, `calls` every driver call,
and `meetings` each create or delete of one VLAN on one switch that began while another was under
way there.

`save`, `tick`, and `manual_retry` are the service's own reconcile, tick, and manual retry. A save
runs in the reservation's pass slot, as the consumer's does.
"""

import threading
import time
import uuid
from contextlib import contextmanager

from app.models.vlan_assignment import VlanAssignment
from app.services import nats_consumer
from app.services.vlan_define import DefineRecord, owed_switches
from app.services.wiring_retry_service import reattempt_reservation, run_wiring_retry_tick
from sqlalchemy import event, select, update

from tests._held_allocation_stage import P1, P2
from tests._number_hold_stage import HoldStage

ATTEMPTS = nats_consumer.WIRING_DRIVER_ATTEMPTS
SECRET = "hunter2 said the switch"


class PathStage(HoldStage):
    def __init__(self, sessions, vlan: int = 300):
        super().__init__(sessions, vlan)
        self.t1, self.t2 = str(uuid.uuid4()), str(uuid.uuid4())
        self._drivers |= {self.t1: str(uuid.uuid4()), self.t2: str(uuid.uuid4())}
        self.calls: list[tuple] = []
        self.asked: list[str] = []
        self.meetings: list[tuple] = []
        self._under_way: dict[tuple, str] = {}
        self._one = threading.Lock()
        self.rng = None
        # How a refused call fails: the answer, or what it raises.
        self.refusal = {"success": False, "output": None, "error": SECRET, "duration_ms": 1}
        self.results: list[dict] = []

    # --- the switches ---

    def _pause(self):
        if self.rng is not None:
            time.sleep(self.rng.random() * 0.003)

    def _execute(self, driver_path, action, context, **kwargs):
        switch = context.get("HERD_device_id")
        vlan = (kwargs.get("method_kwargs") or {}).get("vlan_id")
        key = (switch, vlan) if action in ("create_vlan", "delete_vlan") else None
        with self._one:
            self.calls.append((switch, action))
            if key is not None:
                if action == "create_vlan":
                    self.asked.append(switch)
                if key in self._under_way:
                    self.meetings.append((self._under_way[key], action))
                self._under_way[key] = action
        try:
            self._pause()
            out = super()._execute(driver_path, action, context, **kwargs)
            self._pause()
        finally:
            if key is not None:
                with self._one:
                    self._under_way.pop(key, None)
        if out["success"]:
            return out
        if isinstance(self.refusal, Exception):
            raise self.refusal
        return dict(self.refusal)

    # --- the fork ---

    def wires(self, *ports) -> list[dict]:
        """As the parent's, and (switch, switch, None) is a trunk between the two."""
        out = []
        for p in ports:
            if isinstance(p, tuple) and len(p) == 3:
                out.append(
                    {
                        "device_a_id": p[0],
                        "port_a": "trunk",
                        "device_b_id": p[1],
                        "port_b": "trunk",
                        "layer": "L1",
                        "physical_connection_id": None,
                        "edge_key": None,
                    }
                )
            else:
                out += super().wires(p)
        return out

    def path(self, *transit, ports=None) -> tuple:
        """P1 on S1 to P2 on S2, across each switch of `transit`."""
        line = [self.s1, *transit, self.s2]
        trunks = [(a, b, None) for a, b in zip(line, line[1:])]
        return (*(ports or (P1, (self.s2, P2))), *trunks)

    # --- the passes ---

    async def save_beside(self, *ports, res: str | None = None) -> None:
        res = res or self.a
        async with nats_consumer.wiring_pass_slot(self.factory(), res):
            await super().save_beside(*ports, res=res)

    async def save(self, *ports) -> None:
        with self.stand_ins():
            await self.save_beside(*ports)

    async def tick_beside(self, *ports) -> None:
        self.stats = await run_wiring_retry_tick(self.factory(), reader=self.reader(*ports))

    async def tick(self, *ports) -> None:
        with self.stand_ins():
            await self.tick_beside(*ports)

    async def retry_beside(self, *ports) -> None:
        answer = await reattempt_reservation(self.a, self.factory(), reader=self.reader(*ports))
        self.results = answer["results"]

    async def manual_retry(self, *ports) -> None:
        with self.stand_ins():
            await self.retry_beside(*ports)

    async def finish(self) -> None:
        """The reservation ends: the freeze, then its teardown."""
        with self.stand_ins():
            await self.end_beside()

    # --- what is known ---

    async def allocation_row(self) -> VlanAssignment:
        async with self.sessions() as s:
            mine = VlanAssignment.reservation_id == uuid.UUID(self.a)
            return await s.scalar(select(VlanAssignment).where(mine))

    async def owed(self) -> list[str]:
        return owed_switches(await self.allocation_row())

    async def record(self, switch: str) -> DefineRecord:
        return DefineRecord.of(await self.allocation_row(), switch)

    async def set_record(self, switch: str, record: DefineRecord) -> None:
        row = await self.allocation_row()
        record.store(row, switch)
        async with self.sessions() as s:
            await s.execute(
                update(VlanAssignment)
                .where(VlanAssignment.id == row.id)
                .values(define_records=row.define_records)
            )
            await s.commit()

    async def switch_rows(self) -> dict[str, dict]:
        """The status answer's rows that are about a switch and no port, by switch."""
        rows = (await self.status_rows()).values()
        return {r["switch_device_id"]: r for r in rows if r["layer"] == "l2" and r["port"] is None}

    async def port_rows(self) -> list[tuple[str, str]]:
        rows = (await self.status_rows()).values()
        return sorted((r["port"], r["status"]) for r in rows if r["port"] is not None)

    async def has_vlan(self, *switches) -> bool:
        number = (await self.allocation_row()).vlan_id
        return all((s, number) in self.vlans for s in switches)


@contextmanager
def statements(engine):
    """Every statement sent on `engine` in the block."""
    sent: list[str] = []
    target = getattr(engine, "sync_engine", engine)

    def _note(_conn, _cursor, statement, *_rest):
        sent.append(statement)

    event.listen(target, "before_cursor_execute", _note)
    try:
        yield sent
    finally:
        event.remove(target, "before_cursor_execute", _note)


# How a create on a transit switch fails, and what of it the record keeps.
def _answer(error):
    return {"success": False, "output": None, "error": error, "duration_ms": 1}


FAILURES = {
    "the_login_is_refused": (
        "login",
        _answer(SECRET),
        "create_vlan failed: driver login failed",
    ),
    "the_call_is_refused": (
        "create_vlan",
        _answer(SECRET),
        "create_vlan failed: the driver reported a failure",
    ),
    "the_driver_answers_no": (
        "create_vlan",
        {"success": True, "output": {"success": False, "error": SECRET}, "error": None},
        "create_vlan failed: the driver reported a failure",
    ),
    "the_call_raises": (
        "create_vlan",
        RuntimeError(SECRET),
        "create_vlan failed: driver raised RuntimeError",
    ),
    "the_call_times_out": (
        "create_vlan",
        _answer("Execution timed out after 30s"),
        "create_vlan failed: Execution timed out after 30s",
    ),
}


async def a_create_that_failed_once(stage: PathStage, how: str) -> None:
    """The case of #2664, up to the save: both ports joined, and T1 without the VLAN."""
    action, stage.refusal, reason = FAILURES[how]
    stage.refuse = {(stage.t1, action)}
    await stage.save(*stage.path(stage.t1))
    stage.refuse = set()
    assert await stage.port_rows() == [(P1, "ACTIVE"), (P2, "ACTIVE")]
    assert await stage.has_vlan(stage.s1, stage.s2) and not await stage.has_vlan(stage.t1)
    (row,) = (await stage.switch_rows()).values()
    allocation = await stage.allocation_row()
    assert (row["switch_device_id"], row["vlan"]) == (stage.t1, allocation.vlan_id)
    assert row["vlan_assignment_id"] == str(allocation.id)
    assert (row["status"], row["intended"], row["in_progress"]) == ("FAILED", "ACTIVE", False)
    assert (row["retryable"], row["settle_token"]) == (True, None)
    assert (row["attempts"], row["last_error"]) == (ATTEMPTS, reason)


async def the_vlan_is_there(stage: PathStage) -> None:
    """Nothing is owed any more, on the switch, in the record, and on the tab."""
    assert await stage.owed() == [] and await stage.switch_rows() == {}
    row = await stage.allocation_row()
    assert await stage.has_vlan(*row.defined_switch_ids)
    assert row.define_records == {} and row.created_switch_ids == row.defined_switch_ids
