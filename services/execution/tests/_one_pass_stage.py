"""A fork save and a retry of one reservation that meet on one port, each step of either
held where the test wants it (WIRE-L2-10). Shared by test_one_pass_drives_a_port.py (SQLite)
and test_one_pass_drives_a_port_live_pg.py (PostgreSQL 16).

`TwoPassStage` is `JoinStage` driven through the consumer's own handler, so a save's version
is stamped or not, and through the two retry channels. Each pass runs as a task on sessions of
its own. `on(who, action, port)` arms a `Stop` at one driver call of one pass: the call waits
until the test lets the switch act, and again until the test lets the answer come back, so the
two passes' calls, answers, and records can be put in any order. `answers[(who, action)]` makes
a call of that pass be lost or answered in a wrong shape (`ANSWERS`).

`left_out` is the invariant, asked when no pass runs: every port the fork asks for and the
switch does not have is waited for, by a row in the join direction or by a version that is not
stamped, and every ACTIVE row's port is in its number. `both_ways` lists the calls that drove
a port into a number and out of it at the same time.
"""

import asyncio
import uuid
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from unittest.mock import patch

from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import l2_join_start, nats_consumer, vlan_service
from app.services.l1_assignment_service import get_wiring_state
from app.services.wiring.upstream import TransientUpstreamError
from app.services.wiring_retry_service import reattempt_reservation, run_wiring_retry_tick
from sqlalchemy import select, update

from tests._driver_audit import no_retry_backoff
from tests._held_allocation_stage import P1, P2
from tests._started_join_stage import JoinStage
from tests._upstream_stub import StubUpstreamReader

WAIT_SECONDS = 20
HELD, APPLIED, DEFERRED = "held", nats_consumer.WIRING_PASS_APPLIED, "deferred"
SAVE, RETRY = "save", "retry"
_WHO: ContextVar[str] = ContextVar("the pass this task runs", default="")
LONG_AGO = datetime(2026, 1, 1, tzinfo=timezone.utc)

# What a driver call can answer beside success. `acted_*`: the switch did it all the same.
ANSWERS = {
    "refused": {"success": False, "output": None, "error": "boom", "duration_ms": 1},
    "acted_then_refused": {"success": False, "output": None, "error": "late", "duration_ms": 1},
    "acted_then_no_result": {"success": True, "output": {"result": False}, "error": None},
    "acted_then_raised": None,
}


class Stop:
    """One driver call held twice: before the switch acts, and before its answer returns."""

    def __init__(self) -> None:
        self.reached, self.act = asyncio.Event(), asyncio.Event()
        self.acted, self.answer = asyncio.Event(), asyncio.Event()

    async def until_sent(self) -> None:
        await asyncio.wait_for(self.reached.wait(), WAIT_SECONDS)

    async def let_it_act(self) -> None:
        self.act.set()
        await asyncio.wait_for(self.acted.wait(), WAIT_SECONDS)

    def let_it_go(self) -> None:
        self.act.set()
        self.answer.set()


class TwoPassStage(JoinStage):
    def __init__(self, sessions, vlan: int = 300):
        super().__init__(sessions, vlan)
        self.wanted: tuple = (P2,)
        self.version = 0
        self.stops: dict[tuple[str, str, str | None], Stop] = {}
        self.answers: dict[tuple[str, str], str] = {}
        self.driven: list[tuple] = []
        self.out: list[tuple] = []
        self.both_ways: list[str] = []
        self.unread: str | None = None
        self.no_template = False
        # The session maker of a pass that has an engine of its own.
        self.maker_of: dict[str, object] = {}

    def factory(self):
        """Sessions for the pass this task runs."""
        maker = self.maker_of.get(_WHO.get(), self.sessions)
        return lambda: maker()

    async def seed(self) -> None:
        """P2 is an ordinary member of N1."""
        await self.seed_n1()
        await self.seed_row(P2)
        self.members.add((self.s1, P2, self.vlan))

    async def owes(self, port, allocation=None, **values) -> uuid.UUID:
        """The port is in its number, and a removal from it failed once."""
        va = allocation or self.n1
        async with self.sessions() as s:
            number = (await s.get(VlanAssignment, va)).vlan_id
        self.members.add((self.s1, port, number))
        fields = {"attempts": 1, "last_error": "boom", **values}
        return await self.seed_row(
            port, status="FAILED", intended="RELEASED", vlan_assignment_id=va, **fields
        )

    async def beside_n1(self, vlan: int, *, older: bool) -> uuid.UUID:
        """Another ACTIVE allocation of the reservation that reaches S1, as a cable between two
        components leaves it. Saves join on the oldest (WIRE-VLAN-1)."""
        va = await self.allocation(vlan, apart=True)
        if older:
            async with self.sessions() as s:
                await s.execute(
                    update(VlanAssignment)
                    .where(VlanAssignment.id == va)
                    .values(created_at=LONG_AGO)
                )
                await s.commit()
        return va

    # --- the switches ---

    def on(self, who: str, action: str, port: str | None = None) -> Stop:
        self.stops[(who, action, port)] = stop = Stop()
        return stop

    def _execute(self, driver_path, action, context, **kwargs):
        kind = self.answers.get((_WHO.get(), action))
        if kind is None:
            return super()._execute(driver_path, action, context, **kwargs)
        if kind != "refused":
            super()._execute(driver_path, action, context, **kwargs)
        if kind == "acted_then_raised":
            raise RuntimeError("the driver child is gone")
        return dict(ANSWERS[kind])

    def _begin(self, call: tuple) -> None:
        opposite = {"add_to_vlan": "remove_from_vlan", "remove_from_vlan": "add_to_vlan"}
        self.driven.append(call)
        _who, action, *port_and_number = call
        if action in opposite:
            if any(c[1:] == (opposite[action], *port_and_number) for c in self.out):
                self.both_ways.append(f"{action} of {port_and_number} beside its opposite")
            self.out.append(call)

    @contextmanager
    def switches(self):
        """The stand-ins, for as long as passes run: patched once, since two passes overlap."""
        real = nats_consumer._run_driver_with_retry

        async def _call(driver_path, action, context, passwords, method_kwargs=None, **kwargs):
            mk = method_kwargs or {}
            call = (_WHO.get(), action, mk.get("port"), mk.get("vlan_id"))
            self._begin(call)
            stop = self.stops.pop(call[:3], None)
            try:
                if stop is None:
                    return await real(
                        driver_path, action, context, passwords, method_kwargs, **kwargs
                    )
                stop.reached.set()
                await asyncio.wait_for(stop.act.wait(), WAIT_SECONDS)
                answer = await real(
                    driver_path, action, context, passwords, method_kwargs, **kwargs
                )
                stop.acted.set()
                await asyncio.wait_for(stop.answer.wait(), WAIT_SECONDS)
                return answer
            finally:
                if call in self.out:
                    self.out.remove(call)

        with ExitStack() as stack:
            for target, fake in (
                ("app.services.driver_loader.load_driver", self._load_driver),
                ("app.services.driver_sandbox.execute_driver_method", self._execute),
                ("app.services.vlan_service.fetch_fabric_id", self.fabric_id),
                ("app.services.nats_consumer._run_driver_with_retry", _call),
            ):
                stack.enter_context(patch(target, new=fake))
            stack.enter_context(no_retry_backoff())
            yield

    async def _device(self, device_id, client=None):
        if self.unread == _WHO.get() and str(device_id) in self._drivers:
            raise TransientUpstreamError("no answer")
        return await super()._device(device_id, client)

    async def _template(self, template_id):
        if self.no_template and _WHO.get() == SAVE:
            return None
        return await super()._template(template_id)

    async def _load_driver(self, db, driver_id, *args):
        if _WHO.get() == SAVE:
            return await super()._load_driver(db, driver_id, *args)
        return "/tmp/driver"

    # --- the passes ---

    def _reader(self) -> StubUpstreamReader:
        return StubUpstreamReader(
            devices=self._device,
            templates=self._template,
            fork_intents=lambda _res: self.wires(*self.wanted),
            protected_ports=lambda _device: frozenset(),
        )

    async def commit(self, *ports) -> str:
        """A new version of the fork that asks for `ports`, and its event."""
        self.wanted, self.version = ports, self.version + 1
        return await self.event()

    async def event(self) -> str:
        """The newest version's event, delivered: what the pass answered, `HELD` when it met
        another pass's drive, `DEFERRED` when an upstream did not answer."""
        _WHO.set(SAVE)
        event = {"reservation_id": self.a, "fork_version": self.version}
        try:
            return await nats_consumer.handle_wiring_changed(
                {**event, "event": "reservation.wiring_changed"},
                self.factory(),
                reader=self._reader(),
            )
        except nats_consumer.WiringPairHeld:
            return HELD
        except TransientUpstreamError:
            return DEFERRED

    async def retry(self) -> dict:
        """One background tick."""
        _WHO.set(RETRY)
        return await run_wiring_retry_tick(self.factory(), reader=self._reader())

    async def by_hand(self) -> dict:
        """One manual retry."""
        _WHO.set(RETRY)
        return await reattempt_reservation(self.a, self.factory(), reader=self._reader())

    # --- the ledger ---

    async def stamped(self) -> bool:
        async with self.sessions() as s:
            state = await get_wiring_state(s, self.a)
        return state is not None and state.last_applied_fork_version == self.version

    async def facts(self, row_id) -> tuple:
        """Every value of a row a pass can write but the revision."""
        async with self.sessions() as s:
            r = await s.get(L2PortAssignment, row_id)
        values = (r.status, r.intended, r.vlan_assignment_id, r.attempts, r.last_error)
        return *values, r.claimed_until

    async def port_rows(self, port: str) -> list[tuple]:
        """(status, intended, number, claimed) of the port's unreleased rows, oldest first."""
        async with self.sessions() as s:
            rows = await s.execute(
                select(L2PortAssignment, VlanAssignment.vlan_id)
                .outerjoin(VlanAssignment, VlanAssignment.id == L2PortAssignment.vlan_assignment_id)
                .where(
                    L2PortAssignment.reservation_id == uuid.UUID(self.a),
                    L2PortAssignment.switch_device_id == uuid.UUID(self.s1),
                    L2PortAssignment.port == port,
                    L2PortAssignment.status != "RELEASED",
                )
                .order_by(L2PortAssignment.created_at, L2PortAssignment.id)
            )
            return [(r.status, r.intended, n, r.claimed_until is not None) for r, n in rows]

    async def left_out(self) -> list[str]:
        """What breaks the invariant now that no pass runs."""
        stamped, wrong = await self.stamped(), list(self.both_ways)
        for port in {P1, P2, *self.wanted}:
            numbers = {
                vlan for switch, name, vlan in self.members if (switch, name) == (self.s1, port)
            }
            rows = await self.port_rows(port)
            for status, _intended, number, _claimed in rows:
                if status == "ACTIVE" and number not in numbers:
                    wrong.append(f"{port} is recorded ACTIVE in {number} and is not there")
            joins = any(intended == "ACTIVE" for _status, intended, _number, _claimed in rows)
            if port in self.wanted and stamped and not numbers and not joins:
                wrong.append(f"{port} is wanted, out of its VLAN, stamped, and on no row")
        return wrong

    async def settle(self) -> None:
        """Everything answers and every claim has ended: a version that is not stamped is applied
        again, as the lag sweep applies it, the tick runs, and one more Commit comes, which a
        row with a pinned reason waits for. Then what the fork asks for is so, and nothing
        else."""
        self.refuse, self.broken, self.answers = set(), set(), {}
        self.unread, self.no_template = None, False
        await self.end_claims()
        for _ in range(3):
            if not await self.stamped():
                await self.event()
            await self.retry()
        assert await self.commit(*self.wanted) == APPLIED
        await self.retry()
        assert await self.left_out() == []
        for port in {P1, P2, *self.wanted}:
            rows = [row[:2] for row in await self.port_rows(port)]
            assert rows == ([("ACTIVE", "ACTIVE")] if port in self.wanted else []), port
        assert {name for _s, name, _v in self.members} == set(self.wanted)


# --- where a save can stop on its way to a join ---


@contextmanager
def _no_number(stage):
    async def _refused(*_args, **_kwargs):
        raise vlan_service.NoFreeVlanNumber("No free VLAN IDs in fabric")

    with patch.object(vlan_service, "find_or_assign_allocation", new=_refused):
        yield


@contextmanager
def _allocation_gone(stage):
    async def _gone(*_args, **_kwargs):
        return False

    with patch.object(l2_join_start, "hold_active_allocation", new=_gone):
        yield


@contextmanager
def _failing(stage, **state):
    for name, value in state.items():
        setattr(stage, name, value)
    try:
        yield
    finally:
        for name, value in state.items():
            setattr(stage, name, type(value)())


# The step of a save that asks for P1 at which it stops, P1 not joined; or none.
SAVE_STOPS = {
    "at_nothing": lambda stage: _failing(stage),
    "at_the_number": _no_number,
    "at_create_vlan": lambda s: _failing(s, answers={(SAVE, "create_vlan"): "refused"}),
    "at_the_template": lambda s: _failing(s, no_template=True),
    "at_the_driver_load": lambda s: _failing(s, broken={s.s1}),
    "at_the_login": lambda s: _failing(s, answers={(SAVE, "login"): "refused"}),
    "at_the_start": _allocation_gone,
}


async def undefined(stage) -> None:
    """No switch has the VLAN defined yet, so a join is preceded by create_vlan."""
    async with stage.sessions() as s:
        await s.execute(update(VlanAssignment).values(defined_switch_ids=[], created_switch_ids=[]))
        await s.commit()


# --- the two passes on one port ---

# The allocation P1's owed removal is on. A save joins on the older of two that reach the
# switch, so the first two are the one it resolves.
OWED_ON = ("the_one_allocation", "the_older_one", "the_younger_one", "another_number")
# When the retry's removal acts, answers, and is recorded, against the save beside it.
ORDERS = ("removed_first", "saved_first", "recorded_inside_the_save")


async def owed_removal(stage: TwoPassStage, owed_on: str) -> uuid.UUID:
    if owed_on == "the_one_allocation":
        return await stage.owes(P1)
    number = stage.vlan + 1 if owed_on == "another_number" else stage.vlan
    va = await stage.beside_n1(number, older=owed_on == "the_older_one")
    return await stage.owes(P1, va)


async def a_save_beside_a_removal(stage, owed_on, stops_at, order) -> str:
    """The retry is inside `remove_from_vlan` of P1 when a save asks for P1 and stops at
    `stops_at`. Answers what the save answered; both passes are over."""
    owed = await owed_removal(stage, owed_on)
    if stops_at == "at_create_vlan":
        await undefined(stage)
    with stage.switches():
        removal = stage.on(RETRY, "remove_from_vlan", P1)
        tick = asyncio.create_task(stage.retry())
        await removal.until_sent()
        held = await stage.facts(owed)
        assert held[:2] == ("FAILED", "RELEASED") and held[-1] is not None
        if order == "removed_first":
            await removal.let_it_act()
        real = nats_consumer._reconcile_l2_memberships

        async def _tick_ends_first(*args, **kwargs):
            removal.let_it_go()
            await tick
            return await real(*args, **kwargs)

        with SAVE_STOPS[stops_at](stage), ExitStack() as stack:
            if order == "recorded_inside_the_save":
                stack.enter_context(
                    patch.object(nats_consumer, "_reconcile_l2_memberships", new=_tick_ends_first)
                )
            answer = await stage.commit(P1, P2)
            if order != "recorded_inside_the_save":
                assert await stage.facts(owed) == held, "the save wrote on the retry's row"
        removal.let_it_go()
        await tick
    return answer
