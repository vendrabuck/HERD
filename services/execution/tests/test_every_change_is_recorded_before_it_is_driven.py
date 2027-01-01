"""A wiring pass records what it is about to ask of a switch before it asks (WIRE-STEP-1,
WIRE-STEP-2), on every layer and in both directions, on SQLite. The races and the same tables
on PostgreSQL 16: test_every_change_is_recorded_before_it_is_driven_live_pg.py.

`StepStage` runs the service's own handler, tick, manual retry, and teardown against a switch
that remembers, and judges each call and each step; see `_step_stage.py`.
"""

import logging

import pytest
from app.database import Base
from app.services import nats_consumer, wiring_settle
from app.services.wiring_due import STARTED_REASONS
from app.services.wiring_settle import SettleRefused
from app.services.wiring_step import is_being_driven
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._step_stage import (
    ADDS,
    CASES,
    CUTS,
    LAYERS,
    NEXT,
    REMOVES,
    History,
    StepStage,
    Trouble,
    a_save_beside_a_removal,
    before,
    one_cut_off,
    then,
)


@pytest.fixture
async def sessions(tmp_path):
    """A database that outlives the connection of a process that ended."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/ledger.db")

    @event.listens_for(engine.sync_engine, "connect")
    def _no_wait_for_the_disk(connection, _record):
        connection.execute("PRAGMA synchronous = OFF")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture(params=LAYERS)
def stage(request, sessions):
    return StepStage(sessions, request.param)


@pytest.mark.parametrize("step", NEXT)
@pytest.mark.parametrize("ends, claim", CUTS, ids=["-".join(cut) for cut in CUTS])
@pytest.mark.parametrize("direction, what", CASES, ids=[f"{d}-{w}" for d, w in CASES])
async def test_a_pass_that_ends_between_its_call_and_its_record(
    stage, direction, what, ends, step, claim
):
    """#2619 and #2594 over the whole space: whatever was there and however the pass ended, the
    row it wrote names the line, and the next pass of any kind acts on it rightly."""
    ended = await one_cut_off(stage, direction, what, ends)
    assert ended != "returned", "the pass was not cut off"
    await stage.judge("the pass that was cut off")
    started = [r for r in await stage.rows() if r.last_error in STARTED_REASONS]
    # A pass whose record was refused ends by raising: its call is over, and so is its claim.
    assert [is_being_driven(r) for r in started] == [ends != "record_refused"]
    if claim == "has_ended":
        await stage.claims_end()
    await then(stage, step)
    await stage.judge(step)
    await stage.settle()
    assert stage.wrong == []


@pytest.mark.parametrize("direction, what", CASES, ids=[f"{d}-{w}" for d, w in CASES])
async def test_a_start_the_database_refuses_drives_nothing(stage, direction, what):
    ended = await one_cut_off(stage, direction, what, "start_refused")
    assert ended == "OperationalError"
    assert stage.changes == 0, "the switch was asked"
    await stage.judge("the start that was refused")
    await stage.settle()
    assert stage.wrong == []


@pytest.mark.parametrize("answer", ["refused", "acted_then_refused", "acted_then_raised"])
@pytest.mark.parametrize("direction", ["adds", "removes"])
async def test_the_answer_is_lost_or_an_error(stage, direction, answer):
    """The switch refuses the change, or makes it and says that it failed, or does not answer:
    the row goes on naming the line in the direction of the call, and one attempt is counted
    for each that was made."""
    await stage.pass_is(lambda: stage.save(*((1,) if direction == "adds" else (0, 1))))
    actions = ADDS if direction == "adds" else REMOVES
    stage.answers = {a: answer for a, layer in actions.items() if layer == stage.layer}
    await stage.pass_is(lambda: stage.save(*((0, 1) if direction == "adds" else (1,))))
    await stage.judge("the answer")
    (row,) = [r for r in await stage.rows() if r.status == "FAILED"]
    # A route that leaves a switch the fork still asks for is part of the pin's next build.
    builds = direction == "adds" or stage.layer == "l3"
    assert row.intended == ("ACTIVE" if builds else "RELEASED")
    assert row.attempts == 3 and row.claimed_until is None
    assert row.last_error in ("boom", "driver raised RuntimeError")
    await stage.settle()
    assert stage.wrong == []


# --- an ordinary save ---


def _asks_nobody(stage: StepStage):
    """What each other channel makes of the rows while a pass is at the switch."""

    async def _look():
        rows = [r for r in await stage.rows() if r.status == "FAILED"]
        stage.seen.append([(is_being_driven(r), r.attempts) for r in rows])
        before = [(r.id, r.revision) for r in rows]
        calls = len(stage.calls)
        stats = await stage.tick()
        assert (stats["rows_due"], stats["settled_owing_nothing"]) == (0, 0)
        by_hand = await stage.by_hand()
        assert {r["outcome"] for r in by_hand["results"]} == {"in_progress"}
        for row in rows:
            with pytest.raises(SettleRefused, match="Another pass is driving"):
                async with stage.sessions() as s:
                    _judge_settle(stage.layer, await s.get(type(row), row.id))
        assert len(stage.calls) == calls
        assert [(r.id, r.revision) for r in await stage.rows() if r.status == "FAILED"] == before

    return _look


def _judge_settle(layer: str, row) -> None:
    wiring_settle._judge(layer, row, wiring_settle.settle_token(layer, row))


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("direction", ["adds", "removes"])
async def test_an_ordinary_save_shows_nobody_a_failure(stage, direction, when, caplog):
    """Between the write and the record the row reads as in progress, no other channel takes it
    or writes on it, no attempt is counted, and no line is logged at WARNING or above."""
    stage.seen = []
    await stage.pass_is(lambda: stage.save(*((1,) if direction == "adds" else (0, 1))))
    caplog.clear()
    with caplog.at_level(logging.INFO):
        ended = await stage.pass_is(
            lambda: stage.save(*((0, 1) if direction == "adds" else (1,))),
            meanwhile=(when, 1, _asks_nobody(stage)),
        )
    assert ended == "returned"
    assert stage.seen == [[(True, 0)]]
    assert [r.message for r in caplog.records if r.levelno >= logging.WARNING] == []
    rows = await stage.rows()
    assert {(r.status, r.attempts, r.last_error, r.claimed_until) for r in rows} == {
        ("ACTIVE", 0, None, None)
    }
    await stage.judge("the save")
    assert stage.wrong == []


# --- another pass at each boundary of the steps ---


@pytest.mark.parametrize("other", ["tick", "by_hand", "end"])
@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("direction, what", CASES, ids=[f"{d}-{w}" for d, w in CASES])
async def test_another_pass_beside_the_call(stage, direction, what, when, other):
    """Between the write and the call, and between the call and the record. After the end no
    other line is added, and what this pass added is removed."""
    if direction == "adds":
        await before(stage, what)
        wanted = (0, 1) if what not in ("a_failed_build", "a_pinned_build") else (0,)
    else:
        await stage.pass_is(lambda: stage.save(0, 1))
        wanted = (1,)
    meanwhile = (when, 1, getattr(stage, other))
    await stage.pass_is(lambda: stage.save(*wanted), meanwhile=meanwhile)
    await stage.judge("both passes")
    await stage.settle()
    assert stage.wrong == []


@pytest.mark.parametrize("line", [0, 2], ids=["the_same_pair", "a_pair_on_one_of_its_ports"])
async def test_a_connect_waits_for_another_pass_on_its_ports(sessions, line):
    """A Layer 1 port carries one cross-connect. A connect that was cancelled may still be
    made, so a save that asks for another pair on one of its ports is applied again later."""
    stage = StepStage(sessions, "l1")
    assert await stage.pass_is(lambda: stage.save(0), Trouble("cancelled", 1)) == "CancelledError"
    ended = await stage.pass_is(lambda: stage.save(line))
    assert ended == ("returned" if line == 0 else "WiringPairHeld")
    assert [call for call in stage.calls if call[0] == "connect_ports"] == [
        ("connect_ports", ("p1", "p2"))
    ]
    await stage.settle()
    assert stage.wrong == []


@pytest.mark.parametrize("picked", [(0,), (0, 1)], ids=["other_routes", "the_same_routes"])
async def test_a_save_beside_a_provision_of_other_routes_is_applied_again(sessions, picked):
    """#2593: a pin another pass is building may be recorded with its routes, not with those
    the save asks for. One with the same routes needs no second look."""
    stage = StepStage(sessions, "l3")
    await stage.pass_is(lambda: stage.save(0, 1), Trouble("stopped_after", 1))
    ended = await stage.pass_is(lambda: stage.save(*picked))
    assert ended == ("WiringPairHeld" if picked == (0,) else "returned")
    await stage.settle()
    assert stage.wrong == []


@pytest.mark.parametrize("picked", [(1,), (0, 1)], ids=["other_routes", "one_route_more"])
async def test_a_save_that_a_retry_overtook_is_applied_again(sessions, picked):
    """The retry read the fork before the save, and recorded the pin with the routes of that
    time after the save had read the ledger and before it started its own change."""
    stage = StepStage(sessions, "l3")
    stage.answers = {"configure_route": "refused"}
    await stage.pass_is(lambda: stage.save(0))
    stage.answers, overtaken = {}, []

    async def _load(*_args):
        if not overtaken:
            overtaken.append(True)
            newer, stage.wanted = stage.wanted, stage.lines((0,))
            await stage.tick()
            stage.wanted = newer
        return "/tmp/driver"

    stage._load_driver = _load
    assert await stage.pass_is(lambda: stage.save(*picked)) == "WiringPairHeld"
    assert overtaken and not await stage.stamped()
    await stage.settle()
    assert stage.wrong == []


@pytest.mark.parametrize("when", ["before", "after"])
async def test_a_save_beside_a_removal_of_a_route_it_asks_for_is_applied_again(sessions, when):
    """The pin names the routes of a change until it is recorded, those it removes too, so equal
    routes do not say that the other pass leaves what the save asks for."""
    stage = StepStage(sessions, "l3")
    await stage.pass_is(lambda: stage.save(0, 1))
    stage.answers = {"remove_route": "refused"}
    await stage.pass_is(lambda: stage.save(0))
    stage.answers = {}

    async def _save():
        with pytest.raises(nats_consumer.WiringPairHeld):
            await stage.save(0, 1)

    assert await stage.pass_is(stage.tick, meanwhile=(when, 1, _save)) == "returned"
    assert not await stage.stamped()
    await stage.settle()
    assert stage.wrong == []


@pytest.mark.parametrize("login", ["ok", "refused"])
@pytest.mark.parametrize("when", ["before", "after"])
async def test_a_save_beside_a_removal_is_applied_again(stage, when, login):
    """#2593: the save asks the switch for nothing while the tick removes the line, whoever the
    switch answers first and whether or not it lets the save in; its version is not stamped."""
    await a_save_beside_a_removal(stage, when, login)
    assert stage.wrong == []


@pytest.mark.parametrize("seed", range(15))
async def test_random_histories(stage, sessions, seed):
    """Every wanted line is on the switch, and every line on the switch has a row that names
    it, after each step and at the end, whatever cut which pass off."""
    history = History(sessions, stage.layer)
    await history.run(seed)
    assert history.wrong == [], history.story()
