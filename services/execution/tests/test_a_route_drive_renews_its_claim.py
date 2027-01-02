"""The claim on a Layer 3 pin lasts one row's budget, whatever the number of routes, and the pass
that drives the pin renews it between its calls (WIRE-CLAIM-13), on SQLite and a clock the test
moves. The races on PostgreSQL 16: test_a_route_drive_renews_its_claim_live_pg.py.

Both directions of the rule:

- a pass that no longer runs holds the pin for at most `claim_budget()` after its last start or
  renewal, and the next tick then drives the pin to its end;
- a pass that still runs never lets its claim end under it, so no other pass drives the pin
  beside it; one that finds its claim taken starts no further call and records no outcome.
"""

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from app.database import Base
from app.models.route_assignment import RouteAssignment
from app.services import nats_consumer, route_service
from app.services.l1_assignment_service import freeze_reservation_wiring
from app.services.route_service import LOST_DRIVE_PENDING_REMOVAL, owe_routes_of_a_lost_drive
from app.services.wiring_claim import ParkHolds, WiringRowClaims, in_utc, l3_call_margin
from app.services.wiring_settle import CLAIMED, NOT_ENDED
from app.services.wiring_step import keep_l3_step, start_l3_step
from sqlalchemy import event, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._route_drive_stage import LEASE, ROUTE_COUNTS, Clock, ClockHistory, RouteStage
from tests._step_stage import LONG_AGO, Trouble

A_SECOND = timedelta(seconds=1)
# Just under one call's worst case at the defaults: three attempts of 30 s and the sleeps.
SLOW = 90.0


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/ledger.db")

    @event.listens_for(engine.sync_engine, "connect")
    def _no_wait_for_the_disk(connection, _record):
        connection.execute("PRAGMA synchronous = OFF")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def clock():
    moved = Clock()
    with moved.read_by_the_service():
        yield moved


async def _start_of(stage: RouteStage, drive: str):
    """Lead the pin to where the pass under test begins, and answer that pass."""
    if drive == "provision":
        return lambda: stage.save_routes(stage.routes)
    kept = stage.routes[: len(stage.routes) // 2]
    others = tuple(route.replace("10.", "11.", 1) for route in stage.routes[len(kept) :])
    before = stage.routes if drive != "delta" else kept + others
    assert await stage.pass_is(lambda: stage.save_routes(before)) == "returned"
    stage.calls.clear()
    if drive == "delta":
        return lambda: stage.save_routes(stage.routes)
    return stage.end if drive == "teardown" else lambda: stage.save_routes(())


# --- a pass that no longer runs ---


@pytest.mark.parametrize("ends", ["stopped_after", "cancelled"])
@pytest.mark.parametrize("drive", ["provision", "delta", "deprovision", "teardown"])
@pytest.mark.parametrize("routes", ROUTE_COUNTS)
async def test_a_pass_cut_off_after_its_first_route_frees_the_pin_after_one_claim(
    sessions, clock, routes, drive, ends
):
    """The same five minutes for one route and for 200. One second before, a tick, a manual
    retry, and the event delivered again leave the pin alone; at the end of the claim the first
    tick drives every route."""
    stage = RouteStage(sessions, clock, routes)
    body = await _start_of(stage, drive)
    assert await stage.pass_is(body, Trouble(ends, 1)) != "returned"
    assert await stage.held_for() == LEASE == timedelta(minutes=5)
    asked = len(stage.calls)

    clock.advance((LEASE - A_SECOND).total_seconds())
    await stage.pass_is(stage.tick)
    await stage.pass_is(stage.by_hand)
    if not stage.ended:
        await stage.told_to_come_again(lambda: stage.pass_is(stage.deliver))
    assert len(stage.calls) == asked, "driven while the claim stood"

    for action, line in stage.landing:
        stage._act(action, line)
    stage.landing = []
    clock.advance(1)
    await stage.pass_is(stage.tick)
    assert stage.on_switch == (set(stage.routes) if drive in ("provision", "delta") else set())
    pin = await stage.pin()
    assert pin is None if drive in ("deprovision", "teardown") else pin.status == "ACTIVE"
    assert stage.wrong == []


@pytest.mark.parametrize("at", [2, 3, 7, 100, 199, 200])
async def test_a_slow_pass_cut_off_later_frees_the_pin_as_soon(sessions, clock, at):
    """After any number of renewals: none of them leaves more than one claim's time."""
    stage = RouteStage(sessions, clock, 200)
    stage.seconds = SLOW
    body = await _start_of(stage, "provision")
    with stage.beside_each_renewal():
        assert await stage.pass_is(body, Trouble("stopped_after", at)) == "Cut"
    assert stage.renewals > 0 and timedelta(0) < await stage.held_for() <= LEASE
    clock.advance((await stage.held_for()).total_seconds())
    stage.seconds = 0
    await stage.pass_is(stage.tick)
    assert stage.on_switch == set(stage.routes) and stage.wrong == []


# --- a pass that still runs ---


async def test_a_drive_of_quick_calls_renews_nothing(sessions, clock):
    """200 routes and 101 seconds: the claim of the start covers them."""
    stage = RouteStage(sessions, clock, 200)
    stage.seconds = 0.5
    with stage.beside_each_renewal():
        assert await stage.pass_is(await _start_of(stage, "provision")) == "returned"
    assert stage.renewals == 0 and len(stage.calls) == 200 and stage.wrong == []


@pytest.mark.parametrize("drive", ["provision", "delta", "deprovision", "teardown"])
async def test_the_claim_of_a_live_slow_pass_never_ends(sessions, clock, drive):
    """200 routes, every call just under its timeout, a tick and a manual retry before and after
    each renewal: `_ask` finds a live claim before every call, and each route is asked for once.
    A drive renews at most once for each of its calls, and once for its record."""
    stage = RouteStage(sessions, clock, 200)
    body = await _start_of(stage, drive)
    stage.seconds = SLOW

    async def _others(_number):
        assert await stage.held_for() > timedelta(0)
        await stage.tick()
        await stage.by_hand()

    with stage.beside_each_renewal(_others, _others):
        assert await stage.pass_is(body) == "returned"
    assert len(stage.calls) == len(set(stage.calls)) == 200
    assert 100 <= stage.renewals <= 200 + 3
    assert stage.wrong == []
    assert await stage.pin() is None or (await stage.pin()).status == "ACTIVE"


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("nth", [1, 2, 5])
@pytest.mark.parametrize("beside", ["save", "the_same_save", "end", "settle_by_hand"])
async def test_another_pass_beside_a_renewal_of_a_retry(sessions, clock, beside, nth, when):
    """The holder is a tick here, so that a save of this process may run beside it. None of them
    drives the pin: the save is told to come again, the admin is refused, and the end leaves the
    pin to its holder, whose routes the next tick then removes."""
    stage = RouteStage(sessions, clock, 10)
    stage.answers = {"login": "refused"}
    await stage.pass_is(await _start_of(stage, "provision"))
    stage.answers, stage.seconds = {}, SLOW
    other = {
        "save": lambda: stage.told_to_come_again(lambda: stage.save_routes(stage.routes[:3])),
        "the_same_save": lambda: stage.told_to_come_again(stage.deliver),
    }.get(beside) or getattr(stage, beside)

    async def _other(number):
        if number == nth:
            held, asked = await stage.held_for(), len(stage.calls)
            assert held > timedelta(0)
            await other()
            assert len(stage.calls) == asked and await stage.held_for() == held

    with stage.beside_each_renewal(**{when: _other}):
        assert await stage.pass_is(stage.tick) == "returned"
    assert stage.renewals >= 5 and len(stage.calls) == len(set(stage.calls)) == 10
    assert stage.told == {
        "save": ["WiringPairHeld"],
        "settle_by_hand": [NOT_ENDED],
    }.get(beside, [])
    stage.seconds = 0
    await stage.settle()
    assert stage.wrong == []


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("nth", [1, 3, 6])
async def test_the_end_of_the_reservation_beside_a_renewal_of_a_save(sessions, clock, nth, when):
    """The end turns the pin's direction and leaves its claim, which the holder still renews."""
    stage = RouteStage(sessions, clock, 10)
    stage.seconds = SLOW

    async def _end(number):
        if number == nth:
            await stage.end()
            assert (await stage.pin()).intended == "RELEASED"
            await stage.settle_by_hand()

    with stage.beside_each_renewal(**{when: _end}):
        assert await stage.pass_is(lambda: stage.save_routes(stage.routes)) == "returned"
    assert [action for action, _line in stage.calls] == ["configure_route"] * 10
    assert stage.told == [CLAIMED]
    stage.seconds = 0
    await stage.settle()
    assert stage.wrong == [] and stage.on_switch == set()


@pytest.mark.parametrize("seed", range(20))
async def test_random_histories_on_the_clock(sessions, clock, seed):
    """Saves, retries, cuts, refused statements, and the end, with calls of any length: five
    minutes after the last of them every pin can be driven, and no live pass loses its own."""
    history = ClockHistory(sessions, clock, seed)
    with history.beside_each_renewal():
        await history.run(seed)
    assert history.wrong == [], history.story()
    assert history.lost == 0


# --- a claim that was lost ---


class _LongCall(RouteStage):
    """The change numbered `long` takes six minutes; every other call takes a second."""

    long: int | None = None

    def takes(self, action: str) -> float:
        return 360 if action == "configure_route" and self.changes == self.long else 1


@pytest.mark.parametrize("long", [1, 2, 5])
@pytest.mark.parametrize("other", ["tick", "by_hand", "end_and_tick"])
async def test_a_save_that_lost_its_claim_stops_and_is_applied_again(sessions, clock, other, long):
    """A call that outlived the claim, and a pass that drove the pin to its end meanwhile. The
    save asks the switch for nothing more, leaves the pin as that pass recorded it, and is not
    stamped."""
    stage = _LongCall(sessions, clock, 5)
    stage.long = long
    recorded = []

    async def _other():
        stage.long = None
        if other == "end_and_tick":
            await stage.end()
            await stage.claims_end()
        await (stage.by_hand() if other == "by_hand" else stage.tick())
        recorded.extend(
            (row.id, row.status, row.routes, row.revision) for row in await stage.rows()
        )

    ended = await stage.pass_is(
        lambda: stage.save_routes(stage.routes), meanwhile=("after", long, _other)
    )
    assert ended == "WiringPairHeld" and not await stage.stamped()
    assert len(stage.calls) == long + 5, "the save went on"
    now = [(row.id, row.status, row.routes, row.revision) for row in await stage.rows()]
    if other == "end_and_tick":
        # The pin is released, and the save's calls may have landed after that.
        assert recorded == []
        ((_id, status, routes, _revision),) = now
        assert (status, [r["destination"] for r in routes]) == ("FAILED", list(stage.routes[:long]))
    else:
        assert now == recorded and now[0][1] == "ACTIVE"
    await stage.settle()
    assert stage.wrong == []


async def test_a_lost_delta_owes_what_it_configured_and_not_what_it_removed(sessions, clock):
    stage = _LongCall(sessions, clock, 4)
    body = await _start_of(stage, "delta")
    stage.long = 3  # two removals, and then the first of two routes

    async def _end_and_tick():
        stage.long = None
        await stage.end()
        await stage.claims_end()
        await stage.tick()

    assert await stage.pass_is(body, meanwhile=("after", 3, _end_and_tick)) == "WiringPairHeld"
    assert [r["destination"] for r in (await stage.pin()).routes] == [stage.routes[2]]
    await stage.settle()
    assert stage.wrong == []


@pytest.mark.parametrize("stamp", ["another", "none"])
@pytest.mark.parametrize("call", ["login", "route", "logout", "record"])
async def test_a_retry_that_lost_its_claim_says_in_progress(sessions, clock, call, stamp, caplog):
    """Wherever the loss is found: before the login, among the routes, before the logout, and
    before the record. Nothing is asked of the switch after it, and the row keeps what it says."""
    stage = RouteStage(sessions, clock, 3)
    stage.answers = {"login": "refused"}
    await stage.pass_is(await _start_of(stage, "provision"))
    stage.answers, pin = {}, await stage.pin()
    asked, lost_at = [], {"login": 0, "route": 2, "logout": 4, "record": 5}[call]
    taken = clock.now + timedelta(minutes=30) if stamp == "another" else None

    async def _lose():
        async with stage.sessions() as s:
            await s.execute(
                update(RouteAssignment)
                .where(RouteAssignment.id == pin.id)
                .values(claimed_until=taken)
            )
            await s.commit()

    real_keep = nats_consumer.keep_l3_step
    stage.takes = lambda action: asked.append(action) or 0

    async def _keep(*args):
        if len(asked) == lost_at:
            await _lose()
            clock.advance((LEASE - l3_call_margin() + A_SECOND).total_seconds())
        return await real_keep(*args)

    answers = []

    async def _by_hand():
        answers.append(await stage.by_hand())

    with patch.object(nats_consumer, "keep_l3_step", _keep):
        assert await stage.pass_is(_by_hand) == "returned"
    assert asked == ["login", *["configure_route"] * 3, "logout"][:lost_at]
    after = await stage.pin()
    assert (after.id, after.status, after.routes) == (pin.id, "FAILED", pin.routes)
    assert after.attempts == pin.attempts, "an outcome was recorded"
    assert (after.claimed_until is None) == (stamp == "none")
    (result,) = answers[0]["results"]
    assert result["outcome"] == "in_progress"
    (said,) = [r for r in caplog.records if getattr(r, "action", "") == "l3_pin_claim_lost"]
    assert said.levelname == "WARNING"


@pytest.mark.parametrize("who", ["a retry", "a save", "a save, and then the end"])
async def test_a_pass_that_lost_its_claim_after_the_last_check_records_nothing(
    sessions, clock, who
):
    """The pass stalls between its last check and its record, and another one takes the pin
    meanwhile. The record is then refused: the pin stays as that pass wrote it."""
    stage = RouteStage(sessions, clock, 2)
    others = [dict(stage._route("10.0.9.0/24"))]
    body, answers = await _start_of(stage, "provision"), []
    if who == "a retry":
        stage.answers = {"login": "refused"}
        await stage.pass_is(body)
        stage.answers = {}

        async def body():
            answers.append(await stage.by_hand())

    taken = clock.now + timedelta(hours=1)
    real = route_service.record_route_active

    async def _record_late(db, *args, **kwargs):
        pin = await stage.pin()
        async with stage.sessions() as s:
            await s.execute(
                update(RouteAssignment)
                .where(RouteAssignment.id == pin.id)
                .values(claimed_until=taken, routes=others)
            )
            if who.endswith("the end"):
                await freeze_reservation_wiring(s, stage.a)
            await s.commit()
        return await real(db, *args, **kwargs)

    with patch.object(route_service, "record_route_active", _record_late):
        ended = await stage.pass_is(body)
    pin = await stage.pin()
    assert (pin.status, pin.routes, in_utc(pin.claimed_until)) == ("FAILED", others, taken)
    if who == "a retry":
        assert [r["outcome"] for r in answers[0]["results"]] == ["in_progress"]
    else:
        assert ended == "WiringPairHeld"


async def test_a_renewal_the_database_refuses_stops_the_pass(sessions, clock):
    """It raises: nothing more is asked of the switch, the pin names what may be there, and the
    claim of the save that raised is ended, so the event that is delivered again drives it."""
    stage = RouteStage(sessions, clock, 10)
    stage.seconds = SLOW

    async def _refused(number):
        if number == 2:
            raise OperationalError("statement", {}, Exception("refused"))

    with stage.beside_each_renewal(_refused):
        with pytest.raises(OperationalError):
            await stage.pass_is(lambda: stage.save_routes(stage.routes))
    asked = len(stage.calls)
    assert 1 <= asked < 10
    pin = await stage.pin()
    assert (pin.status, len(pin.routes), pin.claimed_until) == ("FAILED", 10, None)
    stage.seconds = 0
    await stage.settle()
    assert stage.wrong == []


# --- the parts ---


async def _started(stage: RouteStage, claims, holds=None):
    drive = [("configure_route", stage._route(d)) for d in stage.routes]
    async with stage.sessions() as s:
        return await start_l3_step(
            s, stage.a, stage.switch, "ACTIVE", drive, claims=claims, holds=holds
        )


async def test_the_margin_decides_to_the_microsecond_whether_a_claim_is_renewed(sessions, clock):
    stage, claims, holds = RouteStage(sessions, clock, 2), WiringRowClaims(), ParkHolds()
    step = await _started(stage, claims, holds)
    first = claims.held[step.row_id]
    clock.now = first - l3_call_margin()
    async with stage.sessions() as s:
        assert await keep_l3_step(s, step, claims, holds)
        assert claims.held[step.row_id] == first
        clock.now += timedelta(microseconds=1)
        assert await keep_l3_step(s, step, claims, holds)
    renewed = claims.held[step.row_id]
    assert renewed == clock.now + LEASE and await stage.held_for() == LEASE
    assert [(row_id, stamp) for _m, row_id, stamp in holds.held] == [(step.row_id, renewed)]
    assert holds.opposed == set() and claims.lost == set()


async def test_a_claim_past_its_end_is_renewed_while_nobody_has_taken_it(sessions, clock):
    stage, claims = RouteStage(sessions, clock, 1), WiringRowClaims()
    step = await _started(stage, claims)
    clock.advance(3600)
    async with stage.sessions() as s:
        assert await keep_l3_step(s, step, claims, None)
    assert await stage.held_for() == LEASE


@pytest.mark.parametrize("stamp", [None, LONG_AGO])
async def test_a_renewal_writes_only_over_its_own_stamp(sessions, clock, stamp):
    stage, claims, holds = RouteStage(sessions, clock, 1), WiringRowClaims(), ParkHolds()
    step = await _started(stage, claims, holds)
    async with stage.sessions() as s:
        await s.execute(update(RouteAssignment).values(claimed_until=stamp))
        await s.commit()
        clock.advance(200)
        assert not await keep_l3_step(s, step, claims, holds)
    pin = await stage.pin()
    assert (pin.claimed_until is None) == (stamp is None)
    assert claims.held == {} == claims.held_direction and claims.lost == {step.row_id}
    assert holds.opposed == {(stage.switch, str(step.row_id))}


async def test_a_renewal_writes_only_its_own_row(sessions, clock):
    """Two passes that started at the same instant have the same stamp."""
    stage, beside = (RouteStage(sessions, clock, 1) for _ in range(2))
    claims = WiringRowClaims()
    step = await _started(stage, claims)
    await _started(beside, WiringRowClaims())
    clock.advance(200)
    async with stage.sessions() as s:
        assert await keep_l3_step(s, step, claims, None)
    assert await stage.held_for() == LEASE
    assert await beside.held_for() == LEASE - timedelta(seconds=200)


async def test_a_success_is_recorded_under_the_claim_of_its_own_row(sessions, clock):
    """Another reservation's pin with the same stamp does not stand for the one that was lost. The
    wiring state is read before the pin, and a record that is refused holds neither."""
    stage, beside = (RouteStage(sessions, clock, 1) for _ in range(2))
    claims = WiringRowClaims()
    step = await _started(stage, claims)
    await _started(beside, WiringRowClaims())
    taken = clock.now + timedelta(hours=1)
    async with stage.sessions() as s:
        await s.execute(
            update(RouteAssignment)
            .where(RouteAssignment.id == step.row_id)
            .values(claimed_until=taken)
        )
        await s.commit()
        held, read = (step.row_id, claims.held[step.row_id]), []

        def _note(_conn, _cursor, statement, *_rest):
            read.append("state" if "_wiring_state" in statement else "pin")

        engine = stage.sessions.kw["bind"].sync_engine
        event.listen(engine, "before_cursor_execute", _note)
        try:
            said = await route_service.record_route_active(s, stage.a, stage.switch, [], held=held)
        finally:
            event.remove(engine, "before_cursor_execute", _note)
        assert said is route_service.CLAIM_LOST and not s.in_transaction()
        assert read == ["state", "pin"]
    pin = await stage.pin()
    assert (pin.status, in_utc(pin.claimed_until)) == ("FAILED", taken)
    assert await beside.held_for() == LEASE


@pytest.mark.parametrize("live", ["FAILED", "ACTIVE", None])
@pytest.mark.parametrize("routes", [0, 2])
async def test_the_routes_of_a_lost_drive_are_owed_only_when_no_pin_names_them(
    sessions, clock, live, routes
):
    stage = RouteStage(sessions, clock, routes)
    asked = [stage._route(d) for d in stage.routes]
    async with stage.sessions() as s:
        if live is not None:
            kept = RouteAssignment(
                reservation_id=uuid.UUID(stage.a), device_id=uuid.UUID(stage.switch), status=live
            )
            kept.routes = []
            s.add(kept)
            await s.commit()
        owed = await owe_routes_of_a_lost_drive(s, stage.a, stage.switch, asked)
    rows = await stage.rows()
    if live is not None or not routes:
        assert owed is None and [r.status for r in rows] == ([live] if live else [])
        return
    (row,) = rows
    assert (row.status, row.intended, row.attempts) == ("FAILED", "RELEASED", 0)
    assert (row.routes, row.last_error, row.claimed_until) == (
        asked,
        LOST_DRIVE_PENDING_REMOVAL,
        None,
    )
