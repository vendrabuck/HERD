"""A reservation's pending join whose allocation may no longer reach the switch of its row, as
a retry meets it (WIRE-RETRY-32). Shared by test_a_retry_asks_whether_its_join_is_reached.py
(SQLite) and test_a_retry_asks_whether_its_join_is_reached_live_pg.py (PostgreSQL 16).

`ReachStage` is `TwoPassStage` with a cable between its two switches that can be cut and put
back. Allocation N1 (`OLD`) lists S2 alone, where port P2 is its member; the reservation
prefers the number `NEW`. Port P1 of S1 has a pending join, and the fork asks for both ports.
`before(state)` puts the pending join and the cable into one of `STATES`.

`asked` holds each switch cabling was asked for, and `cabling` what it answers instead when it
is not None (`LOST_ANSWERS`): the request is then made with the product's own reader against a
stand-in client.

`judge_joins` is the invariant, asked of every `add_to_vlan` a retry drove: at the moment of the
call an ACTIVE allocation of the reservation had that number and reached the switch, on the
cables as they were.
"""

import asyncio
import json
import uuid
from contextlib import ExitStack, nullcontext
from unittest.mock import patch

import httpx
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import nats_consumer, vlan_service, wiring_retry_service
from app.services.l2_membership_service import JOIN_MOVED_PENDING_REMOVAL
from sqlalchemy import select, update

from tests._held_allocation_stage import P1, P2, P3, reservation_preferring
from tests._one_pass_stage import APPLIED, HELD, RETRY, SAVE, SAVE_STOPS, TwoPassStage
from tests._started_join_stage import NIL

OLD, NEW = 300, 700
# Every component is out of numbers.
no_number = SAVE_STOPS["at_the_number"]
ATTEMPTS, REASON = 2, "add_to_vlan failed: boom"
LOG_IN, LOG_OUT = ("login", None, None), ("logout", None, None)
JOIN, REMOVAL, MEMBER = ("FAILED", "ACTIVE"), ("FAILED", "RELEASED"), ("ACTIVE", "ACTIVE")
# The row of a join that left N1: it owes the removal from N1's number.
OWED = (*REMOVAL, OLD, 0, JOIN_MOVED_PENDING_REMOVAL)

# What a pending join's allocation is when the retry reads it, and the number the retry joins
# the port with.
REACHED = {
    # The cable is there: the allocation's stored fabric id is still the component's.
    "reached_by_the_stored_fabric": OLD,
    # A device was cabled to the component since, so its fabric id is another one; S2 is in it.
    "reached_by_an_anchor": OLD,
    # The cable is gone, and the VLAN is defined on S1 itself.
    "reached_by_its_own_switch": OLD,
}
UNREACHED = {"the_cable_was_removed": NEW}
UNUSABLE = {"released": NEW, "gone": NEW, "none": NEW}
STATES = {**REACHED, **UNREACHED, **UNUSABLE}


def _answer(status: int, body) -> httpx.Response:
    request = httpx.Request("GET", "http://cabling/fabric/internal")
    return httpx.Response(status, content=body, request=request)


# How cabling's answer can be lost or be of another shape.
LOST_ANSWERS = {
    "no_answer": httpx.ConnectError("down at 10.0.0.9"),
    "late": httpx.ReadTimeout("late"),
    "a_500": _answer(500, b"{}"),
    "a_404": _answer(404, b"{}"),
    "no_json": _answer(200, b"<html>"),
    "empty": _answer(200, b""),
    "a_list": _answer(200, b"[]"),
    "no_field": _answer(200, b"{}"),
    "no_uuid": _answer(200, json.dumps({"fabric_id": "S1"}).encode()),
}


class _Client:
    """httpx.AsyncClient with one answer to every request."""

    def __init__(self, answer):
        self._answer = answer

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def get(self, *args, **kwargs):
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer


_FETCH = vlan_service.fetch_fabric_id


class ReachStage(TwoPassStage):
    def __init__(self, sessions):
        super().__init__(sessions, OLD)
        self.a = reservation_preferring(NEW)
        self.wanted = (P1, (self.s2, P2))
        self.version = 1
        self.fabrics = {self.s1: self.fabric, self.s2: self.fabric}
        self.asked: list[str] = []
        self.cabling = None
        # (switch, port, number, the fabrics then) of each join asked of a switch.
        self.joins: list[tuple] = []

    # --- the cables ---

    def cut(self) -> None:
        self.fabrics = {self.s1: uuid.uuid4(), self.s2: uuid.uuid4()}

    def cable(self) -> None:
        self.fabrics = dict.fromkeys(self.fabrics, uuid.uuid4())

    async def fabric_id(self, switch_id) -> uuid.UUID:
        self.asked.append(str(switch_id))
        if self.cabling is not None:
            with patch.object(vlan_service.httpx, "AsyncClient", new=_Client(self.cabling)):
                return await _FETCH(str(switch_id))
        return self.fabrics.setdefault(str(switch_id), uuid.uuid4())

    def _execute(self, driver_path, action, context, **kwargs):
        if action == "add_to_vlan":
            mk = kwargs["method_kwargs"]
            switch = context["HERD_device_id"]
            self.joins.append((switch, mk["port"], mk["vlan_id"], dict(self.fabrics)))
        return super()._execute(driver_path, action, context, **kwargs)

    # --- the ledger ---

    async def before(self, state: str, **row) -> uuid.UUID:
        """The ledger and the cables of `state`; the id of the pending join of P1."""
        await self.seed_n1()
        await self.alter(
            self.n1,
            switch_device_ids=[self.s2],
            defined_switch_ids=[self.s2],
            created_switch_ids=[self.s2],
        )
        await self.seed_row(P2, switch=self.s2)
        self.members.add((self.s2, P2, OLD))
        named = self.n1
        if state == "reached_by_an_anchor":
            self.cable()
        elif state == "reached_by_its_own_switch":
            await self.alter(self.n1, defined_switch_ids=[self.s1, self.s2])
            self.cut()
        elif state in ("the_cable_was_removed", "gone", "none"):
            self.cut()
            named = {"gone": uuid.uuid4(), "none": NIL}.get(state, self.n1)
        elif state == "released":
            self.cut()
            named = await self.allocation(OLD + 1, "RELEASED")
        values = {"attempts": ATTEMPTS, "last_error": REASON, **row}
        return await self.seed_row(P1, status="FAILED", vlan_assignment_id=named, **values)

    async def beside(self, intended: str, **row) -> tuple[uuid.UUID, uuid.UUID]:
        """An allocation numbered NEW that lists S1, and a FAILED row of P1 on it."""
        va = await self.allocation(NEW, apart=True)
        return va, await self.seed_row(
            P1, status="FAILED", intended=intended, vlan_assignment_id=va, **row
        )

    async def alter(self, va_id, **values) -> None:
        async with self.sessions() as s:
            await s.execute(
                update(VlanAssignment).where(VlanAssignment.id == va_id).values(**values)
            )
            await s.commit()

    async def rows(self, port: str = P1) -> list[tuple]:
        """(status, intended, number, attempts, reason) of the port's unreleased rows, by
        number."""
        async with self.sessions() as s:
            rows = await s.execute(
                select(L2PortAssignment, VlanAssignment.vlan_id)
                .outerjoin(VlanAssignment, VlanAssignment.id == L2PortAssignment.vlan_assignment_id)
                .where(
                    L2PortAssignment.reservation_id == uuid.UUID(self.a),
                    L2PortAssignment.port == port,
                    L2PortAssignment.status != "RELEASED",
                )
            )
            found = [(r.status, r.intended, n, r.attempts, r.last_error) for r, n in rows]
        return sorted(found, key=lambda row: row[2] or 0)

    async def numbers_of(self, port: str = P1) -> set[int]:
        """The numbers the port is in on the switches."""
        return {vlan for _switch, name, vlan in self.members if name == port}

    async def judge_joins(self) -> None:
        async with self.sessions() as s:
            held = (
                await s.scalars(
                    select(VlanAssignment).where(
                        VlanAssignment.reservation_id == uuid.UUID(self.a),
                        VlanAssignment.status == "ACTIVE",
                    )
                )
            ).all()
        for switch, port, number, fabrics in self.joins:
            reached = [
                va
                for va in held
                if va.vlan_id == number
                and fabrics[switch]
                in {va.fabric_id, *map(fabrics.get, vlan_service.allocation_anchor_switches(va))}
            ]
            assert reached, f"{port} was joined in {number}, which does not reach its switch"

    # --- the passes ---

    async def drive(self, channel: str) -> tuple[list[tuple], dict]:
        """One pass of `channel`, the driver calls it made as (action, port, number), and what
        it answered."""
        before = len(self.driven)
        answer = await (self.retry() if channel == "tick" else self.by_hand())
        await self.judge_joins()
        return [call[1:] for call in self.driven[before:]], answer

    async def teardown_beside(self) -> None:
        """The reservation's terminal teardown, beside another pass."""
        await nats_consumer._teardown_from_ledgers(self.a, self._reader(), self.factory())

    async def finish(self, *, ticks: int = 3) -> None:
        """The switches and cabling answer and every claim has ended: the ticks leave P1 a
        member of one number, on one row, and owe nothing."""
        self.refuse, self.answers, self.cabling = set(), {}, None
        for _ in range(ticks):
            await self.end_claims()
            await self.retry()
        await self.judge_joins()
        rows = await self.rows()
        assert [row[:2] for row in rows] == [MEMBER], rows
        assert await self.numbers_of() == {rows[0][2]}
        assert self.both_ways == [] and self.broken_rule == []


# --- a step of another pass inside the retry ---


def after_the_question(step):
    """`step()` runs once, after the retry found that the allocation does not reach the switch
    and before the lookups another number is assigned with."""
    return _once(wiring_retry_service, "_number_joins", step, before=True)


def after_the_move(step):
    """`step()` runs once, after the join was moved to its new allocation and before its
    start."""
    return _once(wiring_retry_service, "move_pending_join", step, before=False)


def _once(module, name, step, *, before):
    real, left = getattr(module, name), [step]

    async def _call(*args, **kwargs):
        if before and left:
            await left.pop()()
        answer = await real(*args, **kwargs)
        if not before and left:
            await left.pop()()
        return answer

    stack = ExitStack()
    stack.enter_context(patch.object(module, name, new=_call))
    return stack


# --- the table of states, for one channel ---


def session(*calls) -> list[tuple]:
    """The driver calls of one login on a switch."""
    return [LOG_IN, *calls, LOG_OUT]


async def a_retry_joins_on_what_reaches_the_switch(stage, state: str, channel: str) -> None:
    row_id, number = await stage.before(state), STATES[state]
    with stage.switches():
        driven, answer = await stage.drive(channel)
        define = [] if state in REACHED else session(("create_vlan", None, number))
        assert driven == define + session(("add_to_vlan", P1, number))
        rows = await stage.rows()
        if state in UNREACHED:
            # The join keeps its row, and the number it left is owed on another.
            assert rows == [OWED, (*MEMBER, NEW, ATTEMPTS, None)]
        else:
            assert rows == [(*MEMBER, number, ATTEMPTS, None)]
        assert (await stage.row(row_id))[0] == "ACTIVE"
        if channel == "manual":
            (outcome,) = answer["results"]
            told = (outcome["id"], outcome["outcome"], outcome["vlan"])
            assert told == (str(row_id), "reconnected", number)
        await stage.finish()
        assert await stage.numbers_of() == {number}


# --- another pass beside the retry ---


async def a_save_that_keeps_the_port(stage):
    await stage.commit(*stage.wanted)


async def a_save_that_drops_the_port(stage):
    await stage.commit((stage.s2, P2))


async def the_end(stage):
    await stage.end()
    await stage.teardown_beside()


async def another_retry(stage):
    await stage.by_hand()


OTHERS = {
    f.__name__: f
    for f in (a_save_that_keeps_the_port, a_save_that_drops_the_port, the_end, another_retry)
}
STOPS = ("after_the_question", "after_the_move", "inside_the_join")


async def another_pass_beside_a_moving_join(stage, other: str, stop: str) -> None:
    """The retry finds its allocation out of reach, and `other` runs whole at `stop`. Then
    everything answers: the port is in the one number of its one row, or, when it is not asked
    for any more, in none."""
    await stage.before("the_cable_was_removed")

    async def _other():
        await asyncio.create_task(OTHERS[other](stage))

    with stage.switches():
        if stop == "inside_the_join":
            held = stage.on(RETRY, "add_to_vlan", P1)
            retry = asyncio.create_task(stage.drive("tick"))
            await held.until_sent()
            await _other()
            held.let_it_go()
            await retry
        else:
            at = after_the_question if stop == "after_the_question" else after_the_move
            with at(_other):
                await stage.drive("tick")
        assert ("add_to_vlan", P1, OLD) not in [call[1:] for call in stage.driven]
        if other in ("the_end", "a_save_that_drops_the_port"):
            for _ in range(3):
                await stage.end_claims()
                if other != "the_end" and not await stage.stamped():
                    await stage.event()
                await stage.retry()
            assert await stage.rows() == [] and await stage.numbers_of() == set()
        else:
            if not await stage.stamped():
                await stage.commit(*stage.wanted)
            await stage.finish()
            assert await stage.numbers_of() == {NEW}
        assert stage.both_ways == []


# What becomes of the moved join, and what the save that read its row before then answers.
MOVED_JOINS = {"lands": HELD, "lands_in_the_same_number": HELD, "fails": APPLIED, "none": APPLIED}


async def a_save_that_read_the_rows_before_the_move(stage, join: str) -> None:
    """The save drops the port. It has read the ledger when a retry that read the fork before
    it moves the join (`none`: it is assigned no number). A save that finds the port joined is
    applied again, and at the end the port is out and on no row."""
    if join == "lands_in_the_same_number":
        stage.a = reservation_preferring(OLD)
    await stage.before("the_cable_was_removed")
    older, newer = stage.wanted, ((stage.s2, P2), (stage.s1, P3))
    if join == "fails":
        stage.answers[RETRY, "add_to_vlan"] = "acted_then_refused"
    with stage.switches():
        creates = stage.on(SAVE, "login")
        save = asyncio.create_task(stage.commit(*newer))
        await creates.until_sent()
        login = stage.on(SAVE, "login")  # past its create of the VLAN, which the retry waits for
        creates.let_it_go()
        await login.until_sent()
        stage.wanted = older
        with no_number(stage) if join == "none" else nullcontext():
            await asyncio.create_task(stage.drive("tick"))
        stage.wanted = newer
        login.let_it_go()
        assert await save == MOVED_JOINS[join]
        for _ in range(3):
            await stage.end_claims()
            if not await stage.stamped():
                await stage.event()
            await stage.retry()
        assert await stage.stamped()
        assert await stage.rows() == [] and await stage.numbers_of() == set()
