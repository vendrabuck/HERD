"""A released allocation whose VLAN is being deleted, step by step (WIRE-VLAN-14). Shared by
test_a_released_number_waits_for_its_delete.py (SQLite) and
test_a_released_number_waits_for_its_delete_live_pg.py (PostgreSQL 16).

`HoldStage` is `EndedStage` with switches that keep what they were told: `vlans` is every
(switch, number) that is defined. `CALLERS` are the passes that release reservation A's
allocation N1, or undo a definition it could not record, each through the service's own entry
point. `stopped(at)` calls `at(step)` at every step between the release and the end of the
deletes, where the pass has no transaction open, so the number can be asked for there:

- `released`: the release is committed;
- `before the question`, `after the question`: whether the number is in use otherwise;
- `before the session`, then `before` and `after` each of `login`, `delete_vlan`, and `logout`,
  and `after the session`: for each switch in turn.
"""

import functools
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.schemas.wiring_settle import WiringRowSettleRequest
from app.services import nats_consumer, vlan_service
from app.services.vlan_service import VLAN_MIN, FabricResolver, find_or_assign_allocation
from app.services.wiring.upstream import TransientUpstreamError
from app.services.wiring_claim import claim_budget, claim_is_live, in_utc
from app.services.wiring_retry_service import run_wiring_retry_tick
from app.services.wiring_settle import settle_token, settle_wiring_row
from sqlalchemy import delete, select, update

from tests._ended_stage import Cut, EndedStage, stage_teardown
from tests._held_allocation_stage import P1, P2, reservation_preferring
from tests._settle_stage import REASON
from tests._upstream_stub import StubUpstreamReader, always

SESSION = ("login", "delete_vlan", "logout")
ONE_SWITCH = [
    "before the session",
    *(f"{when} {action}" for action in SESSION for when in ("before", "after")),
    "after the session",
]
QUESTION = ["before the question", "after the question"]
# What `stopped` passes for a release with two switches to delete from, and for an undo.
OF_A_RELEASE = ["released", *QUESTION, *ONE_SWITCH, *ONE_SWITCH]
OF_AN_UNDO = ["released", *QUESTION, *ONE_SWITCH]


class HoldStage(EndedStage):
    """N1's number is VLAN_MIN, so it is the lowest free one whenever it is free."""

    def __init__(self, sessions, vlan: int = VLAN_MIN):
        super().__init__(sessions, vlan)
        self.a = reservation_preferring(vlan)
        self.vlans: set[tuple[str, int]] = set()
        self._at = None
        self._session = None

    # --- the switches ---

    def _execute(self, driver_path, action, context, **kwargs):
        out = super()._execute(driver_path, action, context, **kwargs)
        key = (context.get("HERD_device_id"), (kwargs.get("method_kwargs") or {}).get("vlan_id"))
        if not out["success"]:
            return out
        if action == "create_vlan":
            out["output"] = {"result": True, "created": key not in self.vlans}
            self.vlans.add(key)
        elif action == "delete_vlan":
            self.vlans.discard(key)
        return out

    async def seed_n1(self) -> None:
        await super().seed_n1()
        self.vlans |= {(s, self.vlan) for s in (self.s1, self.s2)}

    # --- the steps ---

    async def _stop(self, step: str) -> None:
        if (at := self._at) is not None:
            self._at = None
            try:
                await at(step)
            finally:
                self._at = at

    @contextmanager
    def stopped(self, at):
        """Call `at(step)` at every step of the deletes; `at` itself is not stopped."""
        release = vlan_service.release_allocation_if_orphaned
        question = vlan_service.find_superseding_allocation
        session, run = nats_consumer._run_vlan_definition_op, nats_consumer._run_driver_with_retry

        async def _release(db, va_id):
            done = await release(db, va_id)
            if done:
                await self._stop("released")
            return done

        async def _question(*args, **kwargs):
            await self._stop(QUESTION[0])
            answer = await question(*args, **kwargs)
            await self._stop(QUESTION[1])
            return answer

        async def _session(switch_id, action, *args, **kwargs):
            if action != "delete_vlan":
                return await session(switch_id, action, *args, **kwargs)
            self._session = action
            await self._stop(ONE_SWITCH[0])
            try:
                return await session(switch_id, action, *args, **kwargs)
            finally:
                self._session = None
                await self._stop(ONE_SWITCH[-1])

        async def _run(path, action, *args, **kwargs):
            if self._session is None or self._at is None:
                return await run(path, action, *args, **kwargs)
            await self._stop(f"before {action}")
            answer = await run(path, action, *args, **kwargs)
            await self._stop(f"after {action}")
            return answer

        self._at = at
        with ExitStack() as stack:
            for owner, name, fake in (
                (vlan_service, "release_allocation_if_orphaned", _release),
                (vlan_service, "find_superseding_allocation", _question),
                (nats_consumer, "_run_vlan_definition_op", _session),
                (nats_consumer, "_run_driver_with_retry", _run),
            ):
                stack.enter_context(patch.object(owner, name, new=fake))
            try:
                yield
            finally:
                self._at = None

    # --- the picker ---

    async def asked_for(self, res: str) -> int:
        """The number reservation `res` is assigned on S1 now; the allocation is removed again."""
        async with self.sessions() as s:
            va_id, number = await find_or_assign_allocation(
                s, res, await self.fabric_id(self.s1), [self.s1], FabricResolver(self.fabric_id)
            )
            await s.execute(delete(VlanAssignment).where(VlanAssignment.id == va_id))
            await s.commit()
        return number

    async def is_counted(self) -> bool:
        """Whether N1's number is counted as in use on S1, asked for as the preferred number, by
        A itself too, and as the lowest free one. The three ways agree."""
        asked = [self.a, reservation_preferring(self.vlan)]
        answers = {await self.asked_for(res) != self.vlan for res in asked}
        answers.add(await self._lowest_free() != self.vlan)
        assert len(answers) == 1, "the ways to ask for a number disagree"
        return answers.pop()

    async def _lowest_free(self) -> int:
        """What a reservation is assigned whose preferred number is in use."""
        async with self.sessions() as s:
            taken = VlanAssignment(
                reservation_id=uuid.uuid4(),
                fabric_id=self.fabric,
                vlan_id=4000,
                switch_device_ids=[self.s1],
                status="ACTIVE",
            )
            s.add(taken)
            await s.commit()
            number = await self.asked_for(reservation_preferring(4000))
            await s.delete(taken)
            await s.commit()
        return number

    async def held_until(self, va_id=None):
        async with self.sessions() as s:
            return (await s.get(VlanAssignment, va_id or self.n1)).number_held_until

    async def end_the_hold(self, va_id=None) -> None:
        """The time of the hold is over."""
        past = datetime.now(timezone.utc) - timedelta(seconds=1)
        async with self.sessions() as s:
            await s.execute(
                update(VlanAssignment)
                .where(VlanAssignment.id == (va_id or self.n1))
                .values(number_held_until=past)
            )
            await s.commit()

    async def alter_n1(self, **values) -> None:
        async with self.sessions() as s:
            await s.execute(
                update(VlanAssignment).where(VlanAssignment.id == self.n1).values(**values)
            )
            await s.commit()

    async def rows(self) -> list[L2PortAssignment]:
        """The membership rows of the reservation."""
        async with self.sessions() as s:
            mine = L2PortAssignment.reservation_id == uuid.UUID(self.a)
            return list(await s.scalars(select(L2PortAssignment).where(mine)))

    # --- a pass while the stage's stand-ins are in place already ---

    def reader(self, *ports) -> StubUpstreamReader:
        return StubUpstreamReader(
            devices=self._device,
            templates=self._template,
            fork_intents=always(self.wires(*ports)),
            protected_ports=always(frozenset()),
        )

    async def save_beside(self, *ports, res: str | None = None) -> None:
        args = (self.wires(*ports), self.reader(*ports), self.factory())
        await nats_consumer._reconcile_l2_memberships(res or self.a, *args)

    async def tick_beside(self, *ports) -> None:
        await run_wiring_retry_tick(self.factory(), reader=self.reader(*ports))

    async def end_beside(self) -> None:
        await self.end()
        await stage_teardown(self)

    async def disagreements(self) -> list[tuple[str, int]]:
        """What an ACTIVE allocation says is defined on a switch that does not have it."""
        async with self.sessions() as s:
            rows = await s.scalars(select(VlanAssignment).where(VlanAssignment.status == "ACTIVE"))
            defined = {(sid, va.vlan_id) for va in rows for sid in va.defined_switch_ids}
        return sorted(defined - self.vlans)

    async def listed(self, va_id=None) -> tuple[list, list]:
        async with self.sessions() as s:
            va = await s.get(VlanAssignment, va_id or self.n1)
            return list(va.defined_switch_ids), list(va.created_switch_ids)


# --- the passes that delete a VLAN ---


async def a_save(stage: HoldStage):
    await stage.seed_n1()
    await stage.seed_row(P1)
    return stage.save


async def the_teardown(stage: HoldStage):
    await stage.seed_n1()
    await stage.seed_row(P1)
    await stage.end()
    return stage.teardown


async def _owed(stage: HoldStage, **values):
    await stage.seed_n1()
    row = {"status": "FAILED", "intended": "RELEASED", "last_error": "boom", **values}
    return await stage.seed_row(P1, **row)


async def a_tick(stage: HoldStage):
    await _owed(stage)
    return stage.tick


async def a_manual_retry(stage: HoldStage):
    await _owed(stage)
    return stage.manual_retry


async def a_redrive(stage: HoldStage):
    await _owed(
        stage, last_error="recorded hop unresolvable: driver load failed: DriverPackageError"
    )
    await stage.end()
    return stage.redrive


async def a_settle(stage: HoldStage):
    rid = await _owed(
        stage, last_error=f"recorded hop unresolvable: L2 switch {stage.s1} not found"
    )
    await stage.end()
    body = WiringRowSettleRequest(
        reason=REASON, settle_token=settle_token("l2", await stage.read("l2", rid))
    )

    async def _settle(reader):
        args = (uuid.UUID(stage.a), "l2", rid, uuid.uuid4(), body, stage.factory())
        await settle_wiring_row(*args, reader=reader)

    return functools.partial(stage._run, [], _settle)


async def the_check_of_ended_reservations(stage: HoldStage):
    await stage.seed_n1()
    await stage.end()
    return stage.tick


async def an_undo(stage: HoldStage):
    """A save creates the VLAN on S1 and the reservation ends before that is recorded, so the
    allocation is released with no switch listed."""
    real = vlan_service.record_allocation_defined

    async def _ended_first(db, va_id, *args, **kwargs):
        stage.n1 = va_id
        await stage.end()
        await stage_teardown(stage)
        return await real(db, va_id, *args, **kwargs)

    async def _save():
        with patch.object(vlan_service, "record_allocation_defined", new=_ended_first):
            return await stage.save(P1)

    return _save


RELEASES = (
    a_save,
    the_teardown,
    a_tick,
    a_manual_retry,
    a_redrive,
    a_settle,
    the_check_of_ended_reservations,
)
CALLERS = {body.__name__: body for body in (*RELEASES, an_undo)}


# --- what both suites ask ---


async def every_step_counts_the_number(stage: HoldStage, caller: str) -> None:
    """From the release, or the undo's own hold, to the end of the last delete the number is
    counted at every later step, and right after the pass it is free and the VLAN is gone."""
    drive, steps = await CALLERS[caller](stage), []

    async def _at(step):
        steps.append((step, await stage.is_counted()))

    with stage.stopped(_at):
        await drive()
    assert await stage.held_until() is None
    undo = caller == "an_undo"  # its allocation was released with no switch listed
    expected = [(step, True) for step in (OF_AN_UNDO if undo else OF_A_RELEASE)]
    assert steps == ([("released", False), *expected[1:]] if undo else expected)
    assert await stage.n1_status() == "RELEASED"
    assert await stage.listed() == ([], [])
    if undo:  # the join it parked owes its removal, and keeps the number until that is settled
        await stage.tick()
    assert stage.vlans == set() and not await stage.is_counted()


def _refuses(*pairs):
    async def _set(stage):
        stage.refuse = {(getattr(stage, s), action) for s, action in pairs}

    return _set


def _device_answers(answer):
    async def _set(stage):
        real = stage._device

        async def _device(device_id, client=None):
            if str(device_id) != stage.s1:
                return await real(device_id)
            if isinstance(answer, Exception):
                raise answer
            return answer

        stage._device = _device

    return _set


async def _cabling_is_silent(stage):
    """Cabling is asked because an allocation elsewhere has the number too."""
    await stage.new_allocation(stage.vlan, frozen=False, fabric_id=uuid.uuid4())

    async def _no_answer(switch_id):
        raise TransientUpstreamError("cabling fabric lookup: upstream 503")

    stage.fabric_id = _no_answer


async def _a_port_is_in_the_number(stage):
    """The VLAN stays where a port is joined in the number through another allocation."""
    va = await stage.new_allocation(
        stage.vlan,
        frozen=False,
        fabric_id=uuid.uuid4(),
        switch_device_ids=[],
        defined_switch_ids=[],
        created_switch_ids=[],
    )
    stage.beside = va
    await stage.seed_row(P2, vlan_assignment_id=va, reservation_id=uuid.uuid4())


# How the deletes of a release on S1 and S2 can end without the VLAN gone from both: the
# switches N1 then still lists.
GIVEN_UP = {
    "a_login_refused": (_refuses(("s1", "login")), ["s1"]),
    "a_delete_refused": (_refuses(("s1", "delete_vlan")), ["s1"]),
    "every_delete_refused": (_refuses(("s1", "*"), ("s2", "*")), ["s1", "s2"]),
    "the_switch_is_gone": (_device_answers(None), ["s1"]),
    "the_switch_cannot_be_read": (
        _device_answers(TransientUpstreamError("upstream 503")),
        ["s1", "s2"],
    ),
    "the_question_is_not_answered": (_cabling_is_silent, ["s1", "s2"]),
    "the_number_is_in_use_there": (_a_port_is_in_the_number, ["s1", "s2"]),
}


async def a_delete_given_up_frees_the_number(stage: HoldStage, how: str) -> None:
    change, left = GIVEN_UP[how]
    await stage.seed_n1()
    await stage.end()
    await change(stage)
    steps = []

    async def _at(step):
        steps.append(claim_is_live(await stage.held_until()))

    with stage.stopped(_at):
        await stage.tick()
    assert steps and all(steps), "the number was not held while the pass went on"
    assert await stage.n1_status() == "RELEASED" and await stage.held_until() is None
    listed, created = await stage.listed()
    assert listed == created
    if how != "the_switch_cannot_be_read":  # S1 is read first or second, as the lists order them
        assert sorted(listed) == sorted(getattr(stage, s) for s in left)
    else:
        assert stage.s1 in listed


async def a_cut_off_pass_frees_the_number_by_its_time(
    stage: HoldStage, caller: str, index: int
) -> bool:
    """The process ends at the step `index`: the number stays counted until the hold's time is
    over, then it is free, and the switches the deletes did not settle stay listed. False when
    the caller has fewer steps."""
    drive, steps = await CALLERS[caller](stage), []

    async def _at(step):
        steps.append(step)
        if len(steps) > index:
            raise Cut

    with stage.stopped(_at):
        try:
            await drive()
        except Cut:
            pass
        else:
            return False
    assert await stage.n1_status() == "RELEASED"
    until = await stage.held_until()
    assert claim_is_live(until)
    assert in_utc(until) <= datetime.now(timezone.utc) + claim_budget()
    assert await stage.is_counted()
    await stage.end_the_hold()
    assert not await stage.is_counted()
    listed, created = await stage.listed()
    assert listed and listed == created
    assert {s for s, _vlan in stage.vlans} <= set(listed)
    return True
