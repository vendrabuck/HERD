"""Postgres-live proof that a wiring pass records each change before it asks the switch for it
(WIRE-STEP-1), and that two passes drive no line against each other (WIRE-STEP-2), on every
layer and in both directions, with the service's own handler, tick, manual retry, and teardown:

  - a pass that ended between its call and its record, however it ended, and then each other
    pass while its claim stands: the row names the line, and the next pass acts on it rightly;
  - another pass run to its end before the call and after it;
  - random histories with cuts, refused statements, and cancelled calls;
  - two passes at the same moment, after one that was cut off, `ROUNDS` times for each pair
    (`STEP_RACE_ROUNDS` sets another number);
  - a start and the freeze of its reservation, in both orders, the second party seen waiting on
    the wiring state: the teardown reads the started row, or nothing is started;
  - two starts of one line at the same moment: one drives it, and one row names it.

`_step_stage.py` holds the judgment, and the same tables run on SQLite in
test_every_change_is_recorded_before_it_is_driven.py.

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

import pytest
from app.database import Base
from app.services.l1_assignment_service import freeze_reservation_wiring, hold_wiring_state
from app.services.wiring_claim import WiringRowClaims
from app.services.wiring_step import is_being_driven, start_l1_step, start_l3_step
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._step_stage import (
    CASES,
    ENDS,
    LAYERS,
    NEXT,
    WANTS,
    History,
    StepStage,
    Trouble,
    a_save_beside_a_removal,
    before,
    one_cut_off,
    then,
)
from tests._two_connections import (
    WAIT_SECONDS,
    engine_on,
    one_after_the_other,
    rows_of_reservation,
    seed_foreign,
)

_PG = pg_live_target()
PG_DSN = _PG.dsn
ROUNDS = int(os.environ.get("STEP_RACE_ROUNDS", "8"))

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def schema():
    async with scratch_schema(PG_DSN, Base.metadata, "started_step") as name:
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


@pytest.fixture(params=LAYERS)
def layer(request):
    return request.param


@pytest.mark.parametrize("ends", ENDS)
@pytest.mark.parametrize("direction, what", CASES, ids=[f"{d}-{w}" for d, w in CASES])
async def test_a_pass_that_ends_between_its_call_and_its_record(
    sessions, layer, direction, what, ends
):
    """Each next pass on a reservation of its own, while the claim stands."""
    for step in NEXT:
        stage = StepStage(sessions, layer)
        assert await one_cut_off(stage, direction, what, ends) != "returned"
        await then(stage, step)
        await stage.judge(step)
        await stage.settle()
        assert stage.wrong == [], step


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("direction, what", CASES, ids=[f"{d}-{w}" for d, w in CASES])
async def test_another_pass_beside_the_call(sessions, layer, direction, what, when):
    for other in ("tick", "by_hand", "end"):
        stage = StepStage(sessions, layer)
        if direction == "adds":
            await before(stage, what)
        else:
            await stage.pass_is(lambda stage=stage: stage.save(0, 1))
        wanted = (1,) if direction == "removes" else (0,) if "build" in what else (0, 1)
        await stage.pass_is(
            lambda stage=stage, wanted=wanted: stage.save(*wanted),
            meanwhile=(when, 1, getattr(stage, other)),
        )
        await stage.judge("both passes")
        await stage.settle()
        assert stage.wrong == [], other


async def test_a_save_beside_a_removal_is_applied_again(sessions, layer):
    for when in ("before", "after"):
        for login in ("ok", "refused"):
            stage = StepStage(sessions, layer)
            await a_save_beside_a_removal(stage, when, login)
            assert stage.wrong == [], (when, login)


@pytest.mark.parametrize("seed", range(500, 520))
async def test_random_histories(sessions, layer, seed):
    history = History(sessions, layer)
    await history.run(seed)
    assert history.wrong == [], history.story()


PAIRS = [
    ("the_same_lines", "tick"),
    ("other_lines", "tick"),
    ("other_lines", "by_hand"),
    ("other_lines", "end"),
    ("again", "tick"),
    ("tick", "by_hand"),
    ("tick", "end"),
    ("tick", "tick"),
]


def _pass(stage: StepStage, name: str, rng: random.Random):
    if name == "again":
        return stage.deliver
    if name in ("the_same_lines", "other_lines"):
        picked = (0, 1) if name == "the_same_lines" else rng.choice(WANTS[stage.layer])
        return lambda: stage.save(*picked)
    return getattr(stage, name)


@pytest.mark.parametrize("one, other", PAIRS, ids=["-".join(pair) for pair in PAIRS])
async def test_two_passes_at_the_same_moment(sessions, layer, one, other):
    for number in range(ROUNDS):
        rng = random.Random(f"{layer} {one} {other} {number}")
        stage = StepStage(sessions, layer)
        if rng.random() < 0.5:
            await stage.pass_is(lambda stage=stage: stage.save(1))
        trouble = Trouble(rng.choice(ENDS), rng.randint(1, 2))
        await stage.pass_is(lambda stage=stage: stage.save(0, 1), trouble)
        if rng.random() < 0.7:
            await stage.claims_end()
        await stage.at_once(_pass(stage, one, rng), _pass(stage, other, rng), rng=rng)
        await stage.judge("both passes")
        await stage.settle()
        assert stage.wrong == [], (number, trouble)


# --- two parties on the locks of a start ---


def _starting(stage: StepStage, claims=None):
    claims = claims if claims is not None else WiringRowClaims()

    async def _start(db):
        if stage.layer == "l1":
            ports = stage.lines((0,))[0]
            return await start_l1_step(db, stage.a, stage.switch, ports, "ACTIVE", claims=claims)
        drive = [("configure_route", stage._route(d)) for d in stage.lines((0,))]
        return await start_l3_step(db, stage.a, stage.switch, "ACTIVE", drive, claims=claims)

    return _start


@pytest.fixture(params=["l1", "l3"])  # l2: test_a_join_is_recorded_before_it_is_driven_live_pg.py
async def stage(request, sessions):
    staged = StepStage(sessions, request.param)
    async with sessions() as s:  # so no start commits before it takes its locks
        await hold_wiring_state(s, staged.a)
        await s.commit()
    return staged


def _freezing(stage: StepStage):
    return lambda db: freeze_reservation_wiring(db, stage.a)


async def test_a_freeze_waits_for_a_start_and_the_teardown_reads_its_row(sessions, schema, stage):
    started, _state = await one_after_the_other(
        PG_DSN, sessions, schema, _starting(stage), _freezing(stage)
    )
    assert started is not None
    await stage.pass_is(stage.end)
    (row,) = await stage.rows()
    assert (row.id, row.intended, is_being_driven(row)) == (started.row_id, "RELEASED", True)


async def test_a_start_waits_for_a_freeze_and_drives_nothing(sessions, schema, stage):
    _state, started = await one_after_the_other(
        PG_DSN, sessions, schema, _freezing(stage), _starting(stage)
    )
    assert started is None and await stage.rows() == []


@pytest.mark.parametrize("of", ["l1", "l3"])
async def test_two_starts_of_one_line_at_the_same_moment(sessions, schema, of):
    engines = [engine_on(PG_DSN, schema) for _ in range(2)]
    try:
        for number in range(max(ROUNDS, 25)):
            stage, ready = StepStage(sessions, of), asyncio.Barrier(2)
            if number % 2:  # on a row that is there, or on none
                stage.broken = True
                await stage.pass_is(lambda stage=stage: stage.save(0))

            async def _party(engine, stage=stage, ready=ready):
                async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                    await db.execute(text("SELECT 1"))
                    await db.commit()
                    await ready.wait()
                    return await _starting(stage)(db)

            steps = await asyncio.wait_for(asyncio.gather(*map(_party, engines)), WAIT_SECONDS)
            (step,) = [s for s in steps if s is not None]
            (row,) = await stage.rows()
            assert row.id == step.row_id and is_being_driven(row)
    finally:
        for engine in engines:
            await engine.dispose()
