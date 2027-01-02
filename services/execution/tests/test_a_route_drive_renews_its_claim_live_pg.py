"""Postgres-live proof that a pass which renews its claim on a Layer 3 pin between its route calls
(WIRE-CLAIM-13) never shares the pin:

- a renewal and each other writer of the pin's claim, in both orders, the second party seen
  waiting on the row: a tick's or a manual retry's claim, a save's start, the end of the
  reservation, and an admin's settle, while the claim stands and once it has ended;
- the same pairs at the same moment around the very end of the claim, `ROUNDS` times each
  (`RENEWAL_RACE_ROUNDS` sets another number): the pin is never both kept and taken;
- each of them between the check of a success's record and its write: the pin is locked to the
  record's commit, so none of them writes it there;
- whole passes at the same moment on a clock that the driver calls move, in some rounds past
  the end of the claim: no pass asks for a route after another one has begun to.

`_route_drive_stage.py` holds the clock and the judgment; the tables of the same rule run on
SQLite in test_a_route_drive_renews_its_claim.py.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema of its
own, whose tables are built from the models and which also holds another reservation's rows,
asserted unchanged.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import os
import random
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from app.database import Base
from app.models.route_assignment import RouteAssignment
from app.services import route_service
from app.services.l1_assignment_service import freeze_reservation_wiring
from app.services.wiring_claim import ParkHolds, WiringRowClaims, same_instant
from app.services.wiring_settle import (
    CLAIMED,
    SettleRefused,
    _settle_row,
    is_settled_by_hand,
    settle_token,
)
from app.services.wiring_step import owe_a_started_step, start_l3_step
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._route_drive_stage import Clock, RouteStage
from tests._two_connections import (
    WAIT_SECONDS,
    engine_on,
    one_after_the_other,
    rows_of_reservation,
    seed_foreign,
)

_PG = pg_live_target()
PG_DSN = _PG.dsn
ROUNDS = int(os.environ.get("RENEWAL_RACE_ROUNDS", "8"))

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def schema():
    async with scratch_schema(PG_DSN, Base.metadata, "renewed_claim") as name:
        yield name


@pytest.fixture
async def sessions(schema):
    engine = engine_on(PG_DSN, schema)
    try:
        await assert_connected_schema(engine, schema)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        foreign = await seed_foreign(maker)
        rows = await rows_of_reservation(maker, foreign)
        assert len(rows) == 3
        yield maker
        assert await rows_of_reservation(maker, foreign) == rows
    finally:
        await engine.dispose()


# --- two writers of one claim ---


class Pair:
    """A started provision of two routes whose claim ends `left` from now, and the other party."""

    def __init__(self, stage: RouteStage, other: str):
        self.stage, self.other = stage, other
        self.claims, self.theirs, self.holds = WiringRowClaims(), WiringRowClaims(), ParkHolds()

    async def begin(self, left: timedelta) -> None:
        stage = self.stage
        self.drive = [("configure_route", stage._route(d)) for d in stage.routes]
        async with stage.sessions() as s:
            self.step = await start_l3_step(
                s, stage.a, stage.switch, "ACTIVE", self.drive, claims=self.claims
            )
            if self.other in ("end", "settle"):
                await freeze_reservation_wiring(s, stage.a)
            if self.other == "settle":
                await owe_a_started_step(s, RouteAssignment, self.step.row_id)
            self.token = settle_token("l3", await stage.pin())
            stamp = datetime.now(timezone.utc) + left
            await s.execute(
                update(RouteAssignment)
                .where(RouteAssignment.id == self.step.row_id)
                .values(claimed_until=stamp)
            )
            await s.commit()
        self.claims.held[self.step.row_id] = stamp

    async def renew(self, db) -> bool:
        return await self.claims.renew(db, RouteAssignment, self.step.row_id)

    async def act(self, db) -> bool:
        """The other party; whether it took the pin."""
        row_id, a = self.step.row_id, self.stage.a
        if self.other == "claim":
            return await self.theirs.claim(db, RouteAssignment, row_id, intended="ACTIVE")
        if self.other == "save":
            how = {"claims": self.theirs, "holds": self.holds}
            started = await start_l3_step(db, a, self.stage.switch, "ACTIVE", self.drive, **how)
            return started is not None
        if self.other == "end":
            await owe_a_started_step(db, RouteAssignment, row_id)
            return False
        body = SimpleNamespace(reason="taken off by hand", settle_token=self.token)
        try:
            await _settle_row(db, uuid.UUID(a), "l3", row_id, uuid.uuid4(), body)
        except SettleRefused as refused:
            assert refused.detail == CLAIMED
            await db.rollback()
            return False
        return True

    async def judge(self, kept: bool, took: bool) -> None:
        """Exactly one of them has the pin, or had it last, and the row carries its stamp."""
        assert kept != took
        (row,) = await self.stage.rows(released=True)
        holder = self.claims if kept else self.theirs
        assert same_instant(row.claimed_until, holder.held.get(row.id)) or self.other == "settle"
        assert (row.id in self.claims.lost) == took
        assert (row.status == "RELEASED") == (took and self.other == "settle")
        assert row.intended == ("RELEASED" if self.other in ("end", "settle") else "ACTIVE")


OTHERS = ("claim", "save", "end", "settle")


@pytest.mark.parametrize("left", [-1, 120], ids=["has_ended", "stands"])
@pytest.mark.parametrize("first", ["the_renewal", "the_other"])
@pytest.mark.parametrize("other", OTHERS)
async def test_a_renewal_and_another_writer_one_after_the_other(
    sessions, schema, other, first, left
):
    pair = Pair(RouteStage(sessions, Clock(), 2), other)
    await pair.begin(timedelta(seconds=left))
    renewal_first = first == "the_renewal"
    # Refused with nothing written, it is waited for by nobody; and a claim that matches no row
    # waits for nobody.
    alone = left > 0 and other != "end" if not renewal_first else left > 0 and other == "claim"
    if alone:
        async with sessions() as s:
            kept = await pair.renew(s) if renewal_first else None
            took = await pair.act(s)
            kept = await pair.renew(s) if kept is None else kept
        assert kept and not took
    elif renewal_first:
        kept, took = await one_after_the_other(PG_DSN, sessions, schema, pair.renew, pair.act)
        assert kept and not took
    else:
        took, kept = await one_after_the_other(PG_DSN, sessions, schema, pair.act, pair.renew)
        assert took == (other != "end")
    await pair.judge(kept, took)


@pytest.mark.parametrize("other", OTHERS)
async def test_a_renewal_and_another_writer_at_the_end_of_the_claim(sessions, schema, other):
    engines = [engine_on(PG_DSN, schema) for _ in range(2)]
    won = {True: 0, False: 0}
    try:
        for number in range(max(ROUNDS, 25)):
            rng = random.Random(f"{other} {number}")
            pair, ready = Pair(RouteStage(sessions, Clock(), 2), other), asyncio.Barrier(2)

            async def _party(engine, body, wait, ready=ready):
                async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                    await db.execute(text("SELECT 1"))
                    await db.commit()
                    await ready.wait()
                    await asyncio.sleep(wait)
                    return await body(db)

            await pair.begin(timedelta(milliseconds=rng.uniform(-2, 12)))
            kept, took = await asyncio.wait_for(
                asyncio.gather(
                    _party(engines[0], pair.renew, rng.uniform(0, 0.003)),
                    _party(engines[1], pair.act, rng.uniform(0, 0.003)),
                ),
                WAIT_SECONDS,
            )
            won[kept] += 1
            await pair.judge(kept, took)
    finally:
        for engine in engines:
            await engine.dispose()
    if ROUNDS >= 100 and other != "end":
        assert min(won.values()) >= ROUNDS // 20, f"the race had one winner only: {won}"


@pytest.mark.parametrize("other", OTHERS)
async def test_nobody_writes_the_pin_between_the_check_of_a_record_and_its_write(sessions, other):
    """The claim has ended and nobody has taken the pin, so the success is recorded under it.
    The other party comes right after the record has read the stamp: it meets the record's lock."""
    pair = Pair(RouteStage(sessions, Clock(), 2), other)
    await pair.begin(timedelta(seconds=-1))
    real, met = route_service._record_route_active_once, []

    async def _once(*args, **kwargs):
        async with sessions() as s:
            await s.execute(text("SET lock_timeout = '200ms'"))
            await s.commit()
            with pytest.raises(DBAPIError, match="lock timeout"):
                await pair.act(s)
            await s.rollback()
            await s.execute(text("RESET lock_timeout"))
            await s.commit()
        met.append(other)
        return await real(*args, **kwargs)

    row_id, routes = pair.step.row_id, [route for _method, route in pair.drive]
    with patch.object(route_service, "_record_route_active_once", _once):
        async with sessions() as db:
            held = (row_id, pair.claims.held[row_id])
            await route_service.record_route_active(
                db, pair.stage.a, pair.stage.switch, routes, held=held
            )
    pin = await pair.stage.pin()
    ended = other in ("end", "settle")
    assert met == [other] and pin.id == row_id and pin.claimed_until is None
    assert (pin.status, pin.routes) == ("FAILED" if ended else "ACTIVE", routes)


# --- whole passes ---


class _Uneven(RouteStage):
    """Calls of up to a whole worst case; now and then one that outlives the claim."""

    def takes(self, _action: str) -> float:
        return 320 if self.rng.random() < self.overrun else self.rng.uniform(0, 91)


PASSES = [
    ("save", "tick"),
    ("save", "by_hand"),
    ("save", "end"),
    ("tick", "other_save"),
    ("tick", "by_hand"),
    ("tick", "end"),
    ("tick", "end_and_settle"),
]


def _pass(stage: RouteStage, name: str, rng: random.Random):
    async def _end_and_settle():
        await stage.end()
        await stage.settle_by_hand()

    if name == "save":
        return lambda: stage.save_routes(stage.routes)
    if name == "other_save":
        some = tuple(rng.sample(stage.routes, rng.randint(1, len(stage.routes))))
        return lambda: stage.told_to_come_again(lambda: stage.save_routes(some))
    return _end_and_settle if name == "end_and_settle" else getattr(stage, name)


@pytest.mark.parametrize("overrun", [0, 0.1], ids=["in_time", "overrun"])
@pytest.mark.parametrize("one, other", PASSES, ids=["-".join(pair) for pair in PASSES])
async def test_whole_passes_at_the_same_moment(sessions, one, other, overrun):
    """`one` drives eight routes and renews its claim; `other` comes at any moment of that."""
    clock = Clock()
    with clock.read_by_the_service():
        for number in range(ROUNDS):
            rng = random.Random(f"{one} {other} {overrun} {number}")
            stage = _Uneven(sessions, clock, 8)
            stage.rng, stage.overrun = random.Random(number), 0
            if one == "tick":
                stage.answers = {"login": "refused"}
                await stage.pass_is(lambda stage=stage: stage.save_routes(stage.routes))
                stage.answers = {}
            stage.asked_by.clear()
            stage.overrun = overrun

            async def _later(stage=stage, rng=rng):
                await asyncio.sleep(rng.uniform(0, 0.25))
                await _pass(stage, other, rng)()

            with stage.beside_each_renewal():
                await stage.at_once(
                    stage.named(one, _pass(stage, one, rng)), stage.named(other, _later), rng=rng
                )
            assert stage.taken_turns(), (number, stage.asked_by)
            assert overrun or not stage.lost, number
            if any(is_settled_by_hand(row) for row in await stage.rows(released=True)):
                continue  # what the admin said of the switch is not judged
            await stage.judge("both passes")
            stage.overrun = 0
            await stage.settle()
            assert stage.wrong == [], number
