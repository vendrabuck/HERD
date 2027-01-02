"""One reservation's wiring on one switch of any layer, with a switch that remembers, passes that
are cut off at any step, and the judgment of WIRE-STEP-1. Shared by
test_every_change_is_recorded_before_it_is_driven.py (SQLite) and
test_every_change_is_recorded_before_it_is_driven_live_pg.py (PostgreSQL 16).

`StepStage(sessions, layer)` runs the service's own handler (a save, the end of the
reservation), its retry tick, and its manual retry. A LINE is what a fork asks for: a pair of
ports (l1), a port (l2), or a route of the one switch (l3). `on_switch` is what the switch
has; on l1 a port carries one cross-connect, so a new one ends the old.

The judgment:

- before each call that changes the switch (`_ask`), a committed row names its line in the
  call's direction, under a live claim;
- after each step (`judge`), every line on the switch is named by a row that is not
  `RELEASED`, and every line an `ACTIVE` row names is on the switch;
- no line is added in a step that was started after the reservation ended (`_ask`);
- once everything answers and every claim has ended (`settle`), the switch holds what the fork
  asks for, or nothing after the end, and the rows say exactly that. A line that a row with a
  pinned reason names is left out: no retry drives such a row (WIRE-RETRY-4).

`at_once(...)` runs passes together. `pass_is(...)` runs one pass and ends it as `Trouble` says.
`meanwhile` is another pass run to its end before or after the n-th call of this one.
"""

import asyncio
import random
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.vlan_assignment import VlanAssignment
from app.services import nats_consumer
from app.services.driver_loader import DriverPackageError
from app.services.l1_assignment_service import get_wiring_state
from app.services.nats_consumer import NON_RETRYABLE_REASON_PREFIXES, handle_reservation_event
from app.services.vlan_define import DefineRecord
from app.services.wiring.upstream import ForkIntent, TransientUpstreamError
from app.services.wiring_claim import claim_is_live
from app.services.wiring_due import STARTED_REASONS
from app.services.wiring_retry_service import (
    WiringReservationFrozen,
    reattempt_reservation,
    run_wiring_retry_tick,
)
from app.services.wiring_settle import SETTLE_MODELS
from sqlalchemy import event, select, update
from sqlalchemy.exc import OperationalError

from tests._driver_audit import no_retry_backoff
from tests._upstream_stub import StubUpstreamReader, always

LAYERS = tuple(SETTLE_MODELS)
LONG_AGO = datetime(2026, 1, 1, tzinfo=timezone.utc)
CONFIG_ID = "c0c0c0c0-0000-4000-8000-000000000001"
TEMPLATE = {"id": str(uuid.uuid4()), "name": "T", "sections": []}

LINES = {
    "l1": (("p1", "p2"), ("p3", "p4"), ("p1", "p3")),
    "l2": ("p1", "p2", "p3"),
    "l3": ("10.0.1.0/24", "10.0.2.0/24", "10.0.3.0/24"),
}
# What a fork can ask for. On l1 a port is in one line.
WANTS = {
    "l1": ((), (0,), (1,), (2,), (0, 1)),
    "l2": ((), (0,), (1,), (0, 1), (1, 2), (0, 1, 2)),
    "l3": ((), (0,), (1,), (0, 1), (1, 2), (0, 1, 2)),
}
ADDS = {"connect_ports": "l1", "add_to_vlan": "l2", "configure_route": "l3"}
REMOVES = {"disconnect_ports": "l1", "remove_from_vlan": "l2", "remove_route": "l3"}
CHANGES = {**ADDS, **REMOVES}


class Cut(BaseException):
    """The process ended here: no `except Exception` sees it, and nothing is cleared."""


@dataclass
class Trouble:
    """What ends a pass. At its `at`-th step: "cut" (the process stops) or "refused" (the
    database refuses that statement). At its `at`-th change of the switch: "stopped_before" and
    "stopped_after" (the process stops right before or right after the call), "cancelled" (the
    pass is cancelled during the call, which lands later), "start_refused" and
    "record_refused" (the database refuses the write before the call, or the first one on the
    ledger after it)."""

    kind: str
    at: int

    def __str__(self) -> str:
        return f"{self.kind} at step {self.at}"


OK = {"success": True, "output": {"result": True}, "error": None, "duration_ms": 1}
NO = {"success": False, "output": None, "error": "boom", "duration_ms": 1}
ANSWERS = ("ok", "refused", "acted_then_refused", "acted_then_raised")


class StepStage:
    def __init__(self, sessions, layer: str):
        self.sessions, self.layer = sessions, layer
        self.a, self.switch = str(uuid.uuid4()), str(uuid.uuid4())
        self.driver, self.fabric = str(uuid.uuid4()), uuid.uuid4()
        self.wanted: tuple = ()
        self.version = 0
        self.ended = False
        self.on_switch: set = set()
        self.landing: list = []
        self.answers: dict[str, str] = {}
        self.broken = False
        self.calls: list[tuple] = []
        self.wrong: list[str] = []
        self.log: list[str] = []
        self.trouble: Trouble | None = None
        self.steps = self.changes = 0
        self.at_step = ""
        self.meanwhile: tuple | None = None
        self.frozen_since: int | None = None
        # Two passes at the same moment: each driver call of either waits a random moment.
        self.jitter: random.Random | None = None

    def factory(self):
        return lambda: self.sessions()

    # --- the fork and the switch ---

    def lines(self, picked) -> tuple:
        return tuple(LINES[self.layer][i] for i in picked)

    def _hops(self) -> ForkIntent:
        ports: list[tuple[str, str]] = []
        for n, line in enumerate(self.wanted if not self.ended else ()):
            for port in line if self.layer == "l1" else (line if self.layer == "l2" else "p9",):
                ports.append((port, f"line {n}"))
        hops = ForkIntent(
            [
                {
                    "device_a_id": str(uuid.uuid4()),
                    "port_a": "eth0",
                    "device_b_id": self.switch,
                    "port_b": port,
                    "layer": "L1",
                    "physical_connection_id": None,
                    "edge_key": edge,
                }
                for port, edge in ports
            ]
        )
        if self.layer == "l3" and ports:
            hops.l3_routes = {self.switch: [self._route(d) for d in self.wanted]}
        return hops

    @staticmethod
    def _route(destination: str) -> dict:
        return {
            "destination": destination,
            "interface": "p9",
            "next_hop": "10.9.9.1",
            "validated_config_version_id": CONFIG_ID,
        }

    async def _device(self, device_id, client=None):
        if str(device_id) != self.switch:
            return {"id": str(device_id), "connection_type": "Server", "field_data": {}}
        return {
            "id": self.switch,
            "name": "switch",
            "template_id": TEMPLATE["id"],
            "driver_id": self.driver,
            "driver_sha256": "sha",
            "driver_filename": "driver.zip",
            "connection_type": f"Layer {self.layer[1]} Switch",
            "field_data": {},
        }

    def _reader(self) -> StubUpstreamReader:
        return StubUpstreamReader(
            devices=self._device,
            templates=always(TEMPLATE),
            latest_configs=always({"id": CONFIG_ID, "config": {}}),
            fork_intents=lambda _res: self._hops(),
            protected_ports=always(frozenset()),
        )

    async def _load_driver(self, *_args):
        if self.broken:
            raise DriverPackageError("broken")
        return "/tmp/driver"

    async def _fabric(self, _device_id) -> uuid.UUID:
        return self.fabric

    def _line_of(self, action: str, mk: dict):
        if self.layer == "l1":
            return tuple(sorted((mk["port_a"], mk["port_b"])))
        return (mk["port"], mk["vlan_id"]) if self.layer == "l2" else mk["destination"]

    def _act(self, action: str, line) -> None:
        if action in REMOVES:
            self.on_switch.discard(line)
            return
        if self.layer == "l1":
            self.on_switch = {pair for pair in self.on_switch if not set(pair) & set(line)}
        self.on_switch.add(line)

    def _execute(self, _path, action, _context, **kwargs):
        self._step(action)
        answer = self.answers.get(action, "ok")
        if action in CHANGES and answer != "refused":
            self._act(action, self._line_of(action, kwargs["method_kwargs"]))
        if answer == "acted_then_raised":
            raise RuntimeError("the driver child is gone")
        return dict(OK if answer == "ok" else NO)

    async def _ask(self, action: str, line) -> None:
        """The judgment before a call that changes the switch. A build's row may owe the removal
        already: the reservation ended between its start and its call. A provision removes the
        routes of an earlier one, so on l3 a removal's row may intend the build; and there one
        step has many calls, so one that was started goes on after the end."""
        late = self.frozen_since is not None and self.changes > self.frozen_since
        if action in ADDS and late and (self.layer != "l3" or self.frozen_since == 0):
            self.wrong.append(f"{action} of {line} was asked for after the reservation ended")
        directions = {"RELEASED"} | ({"ACTIVE"} if action in ADDS or self.layer == "l3" else set())
        rows = [row for row in await self.rows() if line in await self.named_by(row)]
        if not any(
            r.status == "FAILED" and r.intended in directions and claim_is_live(r.claimed_until)
            for r in rows
        ):
            said = [(r.status, r.intended, r.last_error, r.claimed_until) for r in rows]
            self.wrong.append(f"{action} of {line} was asked for with {said or 'no row'}")

    # --- a pass and what ends it ---

    def _step(self, what, _cursor=None, statement="", parameters=(), *_args) -> None:
        self.steps += 1
        self.at_step = what if isinstance(what, str) else (statement[:60] or "commit")
        trouble = self.trouble
        if trouble is None:
            return
        if trouble.kind in ("start_refused", "record_refused"):
            if statement.startswith(("INSERT", "UPDATE")) and self._is_the_refused_write(
                trouble, statement, parameters
            ):
                self.trouble = None
                raise OperationalError("statement", {}, Exception("refused"))
            return
        if trouble.kind not in ("cut", "refused") or self.steps < trouble.at:
            return
        if trouble.kind == "cut":
            raise Cut  # and every later step of the pass
        if self.steps == trouble.at and not isinstance(what, str):
            raise OperationalError("statement", {}, Exception("refused"))

    def _is_the_refused_write(self, trouble: Trouble, statement: str, parameters) -> bool:
        if SETTLE_MODELS[self.layer].__tablename__ not in statement:
            return False
        values = parameters.values() if isinstance(parameters, dict) else parameters
        starts = any(value in STARTED_REASONS for value in values if isinstance(value, str))
        if trouble.kind == "start_refused":
            return starts and self.changes == trouble.at - 1
        return not starts and self.changes >= trouble.at

    @contextmanager
    def _switches(self):
        real = nats_consumer._run_driver_with_retry

        async def _call(path, action, context, passwords, method_kwargs=None, **kwargs):
            if action not in CHANGES:
                return await real(path, action, context, passwords, method_kwargs, **kwargs)
            line = self._line_of(action, method_kwargs)
            self.changes += 1
            number = self.changes
            await self._quietly(self._ask(action, line))
            self.calls.append((action, line))
            await self._another_pass("before", number)
            ends = self.trouble.kind if self.trouble and self.trouble.at == number else None
            if ends == "stopped_before":
                raise Cut
            if ends == "cancelled":
                self.landing.append((action, line))
                raise asyncio.CancelledError
            await self._a_moment()
            answer = await real(path, action, context, passwords, method_kwargs, **kwargs)
            await self._a_moment()
            await self._another_pass("after", number)
            if ends == "stopped_after":
                raise Cut
            return answer

        with ExitStack() as stack:
            for target, fake in (
                ("app.services.driver_loader.load_driver", self._load_driver),
                ("app.services.driver_sandbox.execute_driver_method", self._execute),
                ("app.services.vlan_service.fetch_fabric_id", self._fabric),
                ("app.services.nats_consumer._run_driver_with_retry", _call),
            ):
                stack.enter_context(patch(target, new=fake))
            stack.enter_context(no_retry_backoff())
            yield

    async def _a_moment(self) -> None:
        if self.jitter is not None:
            await asyncio.sleep(self.jitter.random() * 0.01)

    async def at_once(self, *bodies, rng: random.Random) -> list[str]:
        """Passes of this reservation at the same moment, each on a connection of its own; the
        names of what they raised, which a save that met another's drive may do."""
        self.jitter, ended = rng, []

        async def _all():
            answers = await asyncio.gather(*(body() for body in bodies), return_exceptions=True)
            for answer in answers:
                if isinstance(answer, BaseException):
                    if not isinstance(answer, nats_consumer.WiringPairHeld):
                        raise answer
                    ended.append(type(answer).__name__)

        try:
            assert await self.pass_is(_all) == "returned"
        finally:
            self.jitter = None
        return ended

    async def _quietly(self, reading):
        """A read of the test's own, which is no step of the pass."""
        steps, trouble, self.trouble = self.steps, self.trouble, None
        try:
            return await reading
        finally:
            self.steps, self.trouble = steps, trouble

    async def _another_pass(self, when: str, number: int) -> None:
        if self.meanwhile is None or self.meanwhile[:2] != (when, number):
            return
        (_when, _number, other), self.meanwhile = self.meanwhile, None
        steps, trouble, changes, self.trouble = self.steps, self.trouble, self.changes, None
        try:
            await other()
        finally:
            self.steps, self.trouble, self.changes = steps, trouble, changes
        if self.frozen_since is None and await self._quietly(self.frozen()):
            self.frozen_since = number

    async def pass_is(self, body, trouble: Trouble | None = None, meanwhile=None) -> str:
        """Run `body()`; what ended it: "returned", or the name of what it raised."""
        engine = self.sessions.kw["bind"].sync_engine
        self.steps = self.changes = 0
        self.frozen_since = 0 if await self.frozen() else None
        self.trouble, self.meanwhile = trouble, meanwhile
        names = ("before_cursor_execute", "commit")
        for name in names:
            event.listen(engine, name, self._step)
        try:
            with self._switches():
                await body()
            return "returned"
        except (Cut, asyncio.CancelledError, OperationalError) as exc:
            if trouble is None:
                raise
            return type(exc).__name__
        except (nats_consumer.WiringPairHeld, TransientUpstreamError) as exc:
            return type(exc).__name__
        finally:
            for name in names:
                event.remove(engine, name, self._step)
            self.trouble = self.meanwhile = None

    # --- the passes ---

    async def _handle(self, message: dict) -> None:
        await handle_reservation_event(message, self.factory(), reader=self._reader())

    async def deliver(self) -> None:
        """The newest version's event, delivered (again)."""
        message = {"event": "reservation.wiring_changed", "reservation_id": self.a}
        await self._handle({**message, "fork_version": self.version})

    async def save(self, *picked: int) -> None:
        self.wanted, self.version = self.lines(picked), self.version + 1
        await self.deliver()

    async def end(self) -> None:
        self.ended = True
        await self._handle(
            {"event": "reservation.completed", "reservation_id": self.a, "device_ids": []}
        )

    async def tick(self) -> dict:
        return await run_wiring_retry_tick(self.factory(), reader=self._reader())

    async def by_hand(self) -> dict | None:
        try:
            return await reattempt_reservation(self.a, self.factory(), reader=self._reader())
        except WiringReservationFrozen:
            return None

    async def claims_end(self) -> None:
        """Time passes: a call that was cancelled lands, and then every claim ends."""
        for action, line in self.landing:
            self._act(action, line)
        self.landing = []
        model = SETTLE_MODELS[self.layer]
        async with self.sessions() as s:
            await s.execute(
                update(model)
                .where(model.reservation_id == uuid.UUID(self.a), model.claimed_until.is_not(None))
                .values(claimed_until=LONG_AGO)
            )
            for va in await s.scalars(select(VlanAssignment)):
                for switch in va.define_records or {}:
                    replace(DefineRecord.of(va, switch), claimed_until=LONG_AGO).store(va, switch)
            await s.commit()

    # --- the ledger ---

    async def rows(self, *, released: bool = False) -> list:
        model = SETTLE_MODELS[self.layer]
        where = [model.reservation_id == uuid.UUID(self.a)]
        if not released:
            where.append(model.status != "RELEASED")
        async with self.sessions() as s:
            return list(await s.scalars(select(model).where(*where).order_by(model.created_at)))

    async def named_by(self, row) -> set:
        """The lines a row names."""
        if self.layer == "l1":
            return {(row.port_a, row.port_b)}
        if self.layer == "l3":
            return {route["destination"] for route in row.routes or []}
        async with self.sessions() as s:
            number = await s.scalar(
                select(VlanAssignment.vlan_id).where(VlanAssignment.id == row.vlan_assignment_id)
            )
        return {(row.port, number)}

    async def stamped(self) -> bool:
        async with self.sessions() as s:
            state = await get_wiring_state(s, self.a)
        return state is not None and state.last_applied_fork_version == self.version

    async def frozen(self) -> bool:
        async with self.sessions() as s:
            state = await s.get(ReservationWiringState, uuid.UUID(self.a))
        return state is not None and state.frozen

    async def judge(self, when: str) -> None:
        """After a step: see the module docstring."""
        named, active = set(), set()
        for row in await self.rows():
            lines = await self.named_by(row)
            named |= lines
            active |= lines if row.status == "ACTIVE" else set()
        for line in sorted(self.on_switch - named, key=str):
            self.wrong.append(f"after {when}: {line} is on the switch, and no row names it")
        for line in sorted(active - self.on_switch, key=str):
            self.wrong.append(f"after {when}: {line} is recorded ACTIVE and is not there")

    async def settle(self) -> None:
        """Everything answers and every claim has ended. An event that was not applied is
        delivered again, as the lag sweep applies it, and then the tick runs."""
        self.answers, self.broken = {}, False
        for _ in range(4):
            await self.claims_end()
            if not self.ended and not await self.stamped():
                await self.pass_is(self.deliver)
            await self.pass_is(self.tick)
            await self.pass_is(self.by_hand)  # a row at the attempts cap waits for it
            await self.judge("a later tick")
            at_rest = all(row.status == "ACTIVE" for row in await self.rows())
            if at_rest and not self.landing and (self.ended or await self.stamped()):
                break
        if not self.ended and await self._pinned():  # a new save is the way out of one
            self.version += 1
            assert await self.pass_is(self.deliver) == "returned"
            await self.judge("a new save")
        rows, pinned = await self.rows(), await self._pinned()
        pinned_ids = {row.id for row in pinned}
        asked_for = set() if self.ended else {self._as_named(line) for line in self.wanted}
        there = {line[0] if self.layer == "l2" else line for line in self.on_switch}
        kept = set()
        for row in pinned:
            kept |= {n[0] if self.layer == "l2" else n for n in await self.named_by(row)}
        if there - kept != asked_for - kept:
            self.wrong.append(f"at the end: {there} on the switch, {asked_for} asked for")
        left = [(r.status, r.intended, r.last_error) for r in rows if r.id not in pinned_ids]
        if any(status != "ACTIVE" for status, *_ in left) or bool(left) != bool(asked_for - kept):
            self.wrong.append(f"at the end: the rows are {left}")
        if self.layer == "l2" and not asked_for and not pinned:
            async with self.sessions() as s:
                held = await s.scalar(
                    select(VlanAssignment.id).where(
                        VlanAssignment.reservation_id == uuid.UUID(self.a),
                        VlanAssignment.status == "ACTIVE",
                    )
                )
            if held is not None:
                self.wrong.append("at the end: a VLAN number is still assigned")

    async def _pinned(self) -> list:
        prefixes = NON_RETRYABLE_REASON_PREFIXES
        return [row for row in await self.rows() if (row.last_error or "").startswith(prefixes)]

    def _as_named(self, line):
        return tuple(sorted(line)) if self.layer == "l1" else line


# --- a pass that ends between its call and its record, and the next one ---


# What was there before the pass that is cut off: the saves (and what goes wrong in them) that
# lead to it. `adds` needs the line off the switch, `removes` needs it on.
BEFORE_AN_ADD = ("nothing", "a_failed_build", "a_pinned_build", "released", "an_owed_removal")
# How the pass ends between its write and its record.
ENDS = ("stopped_before", "stopped_after", "record_refused", "cancelled")
# What comes next.
NEXT = ("tick", "by_hand", "again", "the_same_save", "the_other_way", "end")
# The claim of a pass that ended stands when the next one comes, as it does when an event is
# delivered again, or has ended.
CUTS = [(ends, "stands") for ends in ENDS] + [("stopped_after", "has_ended")]
CASES = [("adds", what) for what in BEFORE_AN_ADD] + [("removes", "an_active_row")]


async def before(stage: StepStage, what: str) -> None:
    """Lead the first line to the state `what`, with the second one wired beside it."""
    if what in ("released", "an_owed_removal"):
        await stage.pass_is(lambda: stage.save(0, 1))
        if what == "an_owed_removal":
            remove = {"l1": "disconnect_ports", "l2": "remove_from_vlan", "l3": "remove_route"}
            stage.answers = {remove[stage.layer]: "refused"}
    if what in ("a_failed_build", "a_pinned_build"):
        stage.answers = {"login": "refused"} if what == "a_failed_build" else {}
        stage.broken = what == "a_pinned_build"
        await stage.pass_is(lambda: stage.save(0))
    elif what != "nothing" or stage.layer != "l3":
        await stage.pass_is(lambda: stage.save(1))
    stage.answers, stage.broken = {}, False


async def one_cut_off(stage: StepStage, direction: str, what: str, ends: str) -> str:
    if direction == "adds":
        await before(stage, what)
        wanted = (0, 1) if what not in ("a_failed_build", "a_pinned_build") else (0,)
    else:
        await stage.pass_is(lambda: stage.save(0, 1))
        wanted = (1,)
    return await stage.pass_is(lambda: stage.save(*wanted), Trouble(ends, 1))


async def a_save_beside_a_removal(stage: StepStage, when: str, login: str) -> None:
    """#2593: the retry tick is removing what a save dropped, and a save asks for it again
    "before" the switch has acted on the removal, or "after"."""
    everything = (0, 1)
    await stage.pass_is(lambda: stage.save(*everything))
    stage.answers = {action: "refused" for action in REMOVES}
    await stage.pass_is(stage.save)
    stage.answers = {}

    async def _save():
        stage.answers = {"login": login}
        try:
            with pytest.raises(nats_consumer.WiringPairHeld):
                await stage.save(*everything)
        finally:
            stage.answers = {}

    assert await stage.pass_is(stage.tick, meanwhile=(when, 1, _save)) == "returned"
    assert not await stage.stamped()
    await stage.judge("both passes")
    await stage.settle()


async def then(stage: StepStage, step: str) -> None:
    if step == "the_same_save":
        picked = [LINES[stage.layer].index(line) for line in stage.wanted]
        await stage.pass_is(lambda: stage.save(*picked))
    elif step == "the_other_way":
        other = (1,) if stage.lines((0,))[0] in stage.wanted else (0, 1)
        await stage.pass_is(lambda: stage.save(*other))
    else:
        await stage.pass_is({"again": stage.deliver}.get(step) or getattr(stage, step))


# --- random histories ---


STEPS = ("save",) * 5 + ("again", "tick", "tick", "manual", "claims_end", "claims_end", "answer")


class History(StepStage):
    """Steps drawn from a seed: saves of any lines, the newest event again, ticks, manual
    retries, the end of every claim, how the switch answers, and the end of the reservation.
    Any pass may be cut off, refused by the database, or cancelled at any step, or have another
    one run to its end beside one of its calls. `log` names them in order."""

    async def _run(self, name: str, body, rng: random.Random) -> None:
        trouble = meanwhile = None
        if rng.random() < 0.55:
            kind = rng.choice(("cut", "cut", "refused", "cancelled"))
            trouble = Trouble(kind, rng.randint(1, 4 if kind == "cancelled" else 60))
        if rng.random() < 0.3 and name != "end":
            other = rng.choice(("tick", "by_hand", "end"))
            meanwhile = (rng.choice(("before", "after")), rng.randint(1, 3), getattr(self, other))
            name = f"{name}, with {other} {meanwhile[0]} its change {meanwhile[1]}"
        ended = await self.pass_is(body, trouble, meanwhile)
        where = f" ({self.at_step})" if ended != "returned" else ""
        self.log.append(f"{name}: {ended}; {trouble or 'no trouble'}{where}")
        await self.judge(self.log[-1])

    async def _one_step(self, rng: random.Random) -> None:
        kind = rng.choice(STEPS)
        if kind == "answer":
            self.broken = rng.random() < 0.15
            self.answers = {
                action: rng.choice(ANSWERS)
                for action in (*(a for a, layer in CHANGES.items() if layer == self.layer), "login")
                if rng.random() < 0.5
            }
            self.answers.pop("login", None) if rng.random() < 0.5 else None
            self.log.append(f"the switch answers {self.answers}, package broken: {self.broken}")
        elif kind == "claims_end":
            await self.claims_end()
            self.log.append("the claims end")
        elif kind == "save" and not self.ended:
            picked = rng.choice(WANTS[self.layer])
            self.wanted, self.version = self.lines(picked), self.version + 1
            await self._run(f"save {picked}", self.deliver, rng)
        elif kind in ("again", "tick", "manual"):
            body = {"again": self.deliver, "tick": self.tick, "manual": self.by_hand}[kind]
            if kind != "again" or self.version:
                await self._run(kind, body, rng)

    async def run(self, seed: int, steps: int = 12) -> None:
        rng = random.Random(seed)
        for _ in range(steps):
            await self._one_step(rng)
            if self.wrong:
                return
        if rng.random() < 0.5 and not self.ended:
            await self._run("end", self.end, rng)
        if self.ended:  # the terminal event is delivered until its teardown has returned
            while await self.pass_is(self.end) != "returned":
                pass
        await self.settle()

    def story(self) -> str:
        return "\n".join([*self.log, "WRONG:", *self.wrong])
