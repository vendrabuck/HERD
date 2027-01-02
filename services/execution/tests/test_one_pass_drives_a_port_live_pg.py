"""Postgres-live proof that one pass at a time drives a port into a VLAN number or out of it
(WIRE-L2-10).

Proven with the real functions on PostgreSQL 16, a save and a retry on an engine each:

  - every combination of _one_pass_stage.py's table: the allocation of the owed removal, the
    step the save stops at, and the order of the switch's two answers and of the two records;
  - a join and a removal in one number, on rows of two allocations, begun at the same moment,
    many rounds: never both are driven, and the port's rows are as one of them left them;
  - the same with either party held at its commit while the other is seen waiting for the row's
    lock: the second one reads what the first one wrote, also a claim written since it began;
  - a failure written by key beside a claim taken at the same moment, and beside one that ends
    while the writer waits: the row is the claim's or the failure's, never both;
  - a join that lands while a retry removes the port from the same number on another allocation:
    its record held at its commit, and the retry held before each of its statements;
  - a save's park of a stale join beside the start of a join on the port's other row;
  - two passes that lock the port's rows, one of them before a commit that changes the rows'
    rank and one after it: both get their locks.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema of its
own, whose tables are built from the models and which also holds another reservation's rows (a
member, and a removal at the attempts cap that no pass selects), asserted unchanged.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.services.l1_assignment_service import hold_wiring_state
from app.services.l2_join_start import start_l2_join
from app.services.l2_membership_service import (
    park_stale_l2_build_unless_number_held,
    record_l2_failed,
    record_l2_membership_active,
)
from app.services.l2_port_drive import live_rows_of_port
from app.services.wiring_claim import ParkHolds, WiringRowClaims
from app.services.wiring_step import start_l2_removal
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import delete, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._held_allocation_stage import P1, P2
from tests._held_at_each_statement import StatementGate, ended_or_blocked
from tests._one_pass_stage import (
    APPLIED,
    HELD,
    ORDERS,
    OWED_ON,
    RETRY,
    SAVE,
    SAVE_STOPS,
    TwoPassStage,
    a_save_beside_a_removal,
)
from tests._two_connections import (
    WAIT_SECONDS,
    Gate,
    engine_on,
    one_after_the_other,
    rows_of_reservation,
    seed_foreign,
)

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


ROUNDS = 40
JOIN, REMOVAL = ("FAILED", "ACTIVE"), ("FAILED", "RELEASED")


@pytest.fixture
async def schema():
    async with scratch_schema(PG_DSN, Base.metadata, "one_pass") as name:
        yield name


@pytest.fixture
async def makers(schema):
    """A session maker of each pass, on an engine of its own."""
    engines = [engine_on(PG_DSN, schema) for _ in range(2)]
    try:
        await assert_connected_schema(engines[0], schema)
        both = [async_sessionmaker(e, expire_on_commit=False) for e in engines]
        foreign = await seed_foreign(both[0])
        before = await rows_of_reservation(both[0], foreign)
        assert len(before) == 3
        yield both
        assert await rows_of_reservation(both[0], foreign) == before
    finally:
        for engine in engines:
            await engine.dispose()


async def _seeded(save, retry) -> TwoPassStage:
    """A reservation of its own, each pass on its session maker."""
    staged = TwoPassStage(save)
    staged.maker_of[RETRY] = retry
    await staged.seed()
    async with save() as s:  # so no start commits before it takes its locks
        await hold_wiring_state(s, staged.a)
        await s.commit()
    return staged


@pytest.fixture
async def stage(makers):
    return await _seeded(*makers)


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("stops_at", SAVE_STOPS)
@pytest.mark.parametrize("owed_on", OWED_ON)
async def test_a_save_beside_a_removal_keeps_the_port_wanted(stage, owed_on, stops_at, order):
    await a_save_beside_a_removal(stage, owed_on, stops_at, order)
    assert await stage.left_out() == []
    with stage.switches():
        await stage.settle()


# --- a join on N1 and a removal on another allocation of its number ---


def _starting(stage, holds=None, row_id=None):
    async def _start(db):
        return await start_l2_join(
            db,
            stage.a,
            stage.n1,
            stage.s1,
            P1,
            claims=WiringRowClaims(),
            holds=holds,
            row_id=row_id,
        )

    return _start


def _removing(stage, owed, va, claims=None):
    async def _remove(db):
        taken = claims if claims is not None else WiringRowClaims()
        number = (va, stage.vlan)
        step = await start_l2_removal(db, stage.a, stage.s1, P1, number, claims=taken, row_id=owed)
        return step is not None

    return _remove


async def _at_once(makers, *parties) -> list:
    """Each party on its own connection, let go at the same moment."""
    ready = asyncio.Barrier(len(parties))

    async def _run(maker, party):
        async with maker() as db:
            await db.scalar(text("SELECT 1"))
            await db.commit()
            await ready.wait()
            return await party(db)

    runs = [_run(m, p) for m, p in zip(makers, parties, strict=True)]
    return await asyncio.wait_for(asyncio.gather(*runs), WAIT_SECONDS)


@pytest.mark.parametrize("own_row", [False, True], ids=["a_first_join", "a_pending_join"])
async def test_a_join_and_a_removal_at_the_same_moment_never_both_go(makers, stage, own_row):
    va = await stage.beside_n1(stage.vlan, older=False)
    owed = await stage.owes(P1, va)
    pending = await stage.seed_row(P1, status="FAILED", last_error="boom") if own_row else None
    seen: Counter = Counter()
    for _ in range(ROUNDS):
        holds, claims = ParkHolds(), WiringRowClaims()
        started, removes = await _at_once(
            makers, _starting(stage, holds), _removing(stage, owed, va, claims)
        )
        assert not (started and removes), "the port is driven both ways"
        seen[bool(started), removes] += 1
        now = {row[:2]: row[3] for row in await stage.port_rows(P1)}
        assert now[REMOVAL] == removes, "a claim nobody drives under is left on the row"
        assert now.get(JOIN, False) == bool(started)
        assert bool(holds.opposed) == (started is None)
        # Back to the state both began from.
        async with makers[0]() as s:
            of_a = L2PortAssignment.reservation_id == uuid.UUID(stage.a)
            await s.execute(update(L2PortAssignment).where(of_a).values(claimed_until=None))
            if pending is None and started:
                await s.execute(
                    delete(L2PortAssignment).where(L2PortAssignment.id == started.row_id)
                )
            await s.commit()
    assert sum(seen.values()) == ROUNDS


async def test_a_removal_that_waited_for_a_start_reads_it(makers, schema, stage):
    """The start is held at its commit, its row not to be seen yet; the retry's claim waits for
    the lock on the owed row, takes it, and gives it back."""
    va = await stage.beside_n1(stage.vlan, older=False)
    owed = await stage.owes(P1, va)
    before, claims = await stage.facts(owed), WiringRowClaims()
    started, removes = await one_after_the_other(
        PG_DSN, makers[0], schema, _starting(stage), _removing(stage, owed, va, claims)
    )
    assert started is not None and removes is False
    assert await stage.facts(owed) == before
    assert claims.lost == {owed} and claims.held == {}


async def test_a_start_that_waited_for_a_claim_reads_it(makers, schema, stage):
    va = await stage.beside_n1(stage.vlan, older=False)
    owed, holds = await stage.owes(P1, va), ParkHolds()
    removes, started = await one_after_the_other(
        PG_DSN, makers[0], schema, _removing(stage, owed, va), _starting(stage, holds)
    )
    assert removes is True and started is None
    assert holds.opposed == {(stage.s1, P1, str(va))}
    assert [row[:2] for row in await stage.port_rows(P1)] == [REMOVAL]


async def test_a_removal_that_waited_for_a_landing_join_settles(makers, schema, stage):
    """The record of a join that landed is held at its commit, the row still to be read as
    started; the retry has its claim and waits for the port's rows."""
    owed = await stage.owes(P1, va := await stage.beside_n1(stage.vlan, older=False))
    joins, claims = WiringRowClaims(), WiringRowClaims()
    async with makers[0]() as s:
        join = await start_l2_join(s, stage.a, stage.n1, stage.s1, P1, claims=joins)

    async def _record(db):
        row = (stage.a, stage.n1, stage.s1, P1)
        return await record_l2_membership_active(db, *row, row_id=join.row_id, claims=joins)

    recorded, removes = await one_after_the_other(
        PG_DSN, makers[0], schema, _record, _removing(stage, owed, va, claims)
    )
    assert recorded.status == "ACTIVE" and removes is False
    assert claims.superseded == {owed}
    assert [row[:2] for row in await stage.port_rows(P1)] == [("ACTIVE", "ACTIVE")]


# --- a failure written by key beside a claim on the row ---


def _failing(stage, holds):
    async def _fail(db):
        return await record_l2_failed(
            db, stage.a, stage.n1, stage.s1, P1, 1, "x", intended="ACTIVE", holds=holds
        )

    return _fail


def _claiming(owed, claims):
    return lambda db: claims.claim(db, L2PortAssignment, owed, intended="RELEASED")


async def test_a_failure_and_a_claim_at_the_same_moment(makers, stage):
    owed = await stage.owes(P1)
    for _ in range(ROUNDS):
        holds, claims = ParkHolds(), WiringRowClaims()
        _row, claimed = await _at_once(makers, _failing(stage, holds), _claiming(owed, claims))
        status, intended, _va, _attempts, _error, until = await stage.facts(owed)
        assert (status, intended) == (REMOVAL if claimed else JOIN)
        assert (until is not None) == claimed == bool(holds.opposed)
        async with makers[0]() as s:
            await s.execute(
                update(L2PortAssignment)
                .where(L2PortAssignment.id == owed)
                .values(intended="RELEASED", claimed_until=None, attempts=1)
            )
            await s.commit()


async def test_a_failure_that_waited_for_a_claim_leaves_the_row(makers, schema, stage):
    owed, holds, claims = await stage.owes(P1), ParkHolds(), WiringRowClaims()
    claimed, _row = await one_after_the_other(
        PG_DSN, makers[0], schema, _claiming(owed, claims), _failing(stage, holds)
    )
    assert claimed and holds.opposed == {(stage.s1, P1, str(stage.n1))}
    assert (await stage.facts(owed))[-1] == claims.held[owed]


async def test_a_claim_that_waited_for_a_failure_is_refused(makers, schema, stage):
    owed, holds, claims = await stage.owes(P1), ParkHolds(), WiringRowClaims()
    _row, claimed = await one_after_the_other(
        PG_DSN, makers[0], schema, _failing(stage, holds), _claiming(owed, claims)
    )
    assert claimed is False and claims.wrong_direction == {owed}
    assert holds.opposed == set()
    assert (await stage.facts(owed))[:2] == JOIN


async def test_a_claim_that_ends_while_the_writer_waits_holds_nothing(makers, schema, stage):
    """The claim was live when the failure write began and has ended when it gets the row: the
    row is judged as it stands under the lock, and written."""
    until = datetime.now(timezone.utc) + timedelta(seconds=60)
    owed, holds = await stage.owes(P1, claimed_until=until), ParkHolds()

    async def _recorded(db):
        await db.execute(
            update(L2PortAssignment)
            .where(L2PortAssignment.id == owed)
            .values(claimed_until=None, attempts=4)
        )
        await db.commit()

    await one_after_the_other(PG_DSN, makers[0], schema, _recorded, _failing(stage, holds))
    assert holds.opposed == set()
    status, intended, _va, attempts, error, claim = await stage.facts(owed)
    assert (status, intended, attempts, error, claim) == (*JOIN, 5, "x", None)


# --- a save's park beside a start on the port's other row ---


@pytest.mark.parametrize("first", ["the_start", "the_park"])
async def test_a_park_and_a_start_on_two_rows_of_one_number(makers, schema, stage, first):
    va = await stage.beside_n1(stage.vlan, older=False)
    pending = await stage.seed_row(P1, status="FAILED", last_error="boom")
    stale = await stage.seed_row(
        P1, status="FAILED", vlan_assignment_id=va, last_error="boom", attempts=2
    )
    async with makers[0]() as s:
        read = await s.get(L2PortAssignment, stale)
    holds = ParkHolds()

    async def _park(db):
        return await park_stale_l2_build_unless_number_held(
            db, stale, "gone", read_row=read, vlan_id=stage.vlan, hold=holds
        )

    start = _starting(stage, row_id=pending)
    parties = (start, _park) if first == "the_start" else (_park, start)
    one, two = await one_after_the_other(PG_DSN, makers[0], schema, *parties)
    started, parked = (one, two) if first == "the_start" else (two, one)
    if first == "the_start":
        assert started.row_id == pending and parked is None
        assert holds.opposed == {(stage.s1, P1, str(stage.n1))}
        assert (await stage.facts(stale))[:2] == JOIN
    else:
        assert started is None and parked.id == stale
        assert (await stage.facts(stale))[:2] == REMOVAL
        assert (await stage.facts(pending))[-1] is None


# --- a join that lands beside each step of a removal in its number ---


@pytest.mark.parametrize("channel", ["retry", "by_hand"])
async def test_a_join_that_lands_at_any_step_of_a_removal_keeps_its_port(makers, schema, channel):
    """The add of a save is on the wire when a retry of the port's owed removal, on another
    allocation of the number, begins. The retry is held before its first statement or commit,
    in the next round before its second, and so on to its last, while the switch answers the
    add and the save records it."""
    names = {who: f"{who}{schema[-12:]}" for who in (SAVE, RETRY)}
    engines = {who: engine_on(PG_DSN, schema, name) for who, name in names.items()}
    passes = [async_sessionmaker(engine, expire_on_commit=False) for engine in engines.values()]
    wrong, settled, step, held = [], [], 0, True
    try:
        while held:
            step += 1
            stage = await _seeded(*passes)
            owed = await stage.owes(P1, await stage.beside_n1(stage.vlan, older=False))
            with stage.switches(), StatementGate(engines[RETRY], step) as gate:
                add = stage.on(SAVE, "add_to_vlan", P1)
                save = asyncio.create_task(stage.commit(P1, P2))
                await add.until_sent()
                removal = asyncio.create_task(getattr(stage, channel)())
                held = await gate.until_it_stops(removal)
                add.let_it_go()
                await ended_or_blocked(save, makers[0], names[SAVE])
                gate.let_go()
                await asyncio.wait_for(asyncio.gather(removal, save), WAIT_SECONDS)
                wrong += [(step, found) for found in await stage.left_out()]
                settled.append((await stage.facts(owed))[0] == "RELEASED")
                await stage.retry()
                assert (await stage.facts(owed))[0] == "RELEASED"
        assert wrong == []
        # The early steps see the join recorded and settle the row, the late ones see it under
        # way and leave the row to the next pass.
        assert set(settled) == {True, False}
    finally:
        for engine in engines.values():
            await engine.dispose()


# --- many ports at once ---


async def test_a_save_and_a_tick_over_many_ports_join_each(makers, stage):
    """Half of the ports owe a removal when a save asks for them all and a tick begins: after
    the version was applied, each port is a member, whichever pass reached it first."""
    ports = [f"0/1/{i}" for i in range(16)]
    va = await stage.beside_n1(stage.vlan, older=False)
    for i, port in enumerate(ports[::2]):
        await stage.owes(port, va if i % 2 else None)
    stage.wanted = (P2, *ports)
    with stage.switches():
        tick = asyncio.create_task(stage.retry())
        answer = await stage.commit(P2, *ports)
        await tick
        assert answer in (APPLIED, HELD) and stage.both_ways == []
        for _ in range(3):
            if not await stage.stamped():
                answer = await stage.event()
            await stage.retry()
        assert await stage.stamped() and stage.both_ways == []
    for port in ports:
        assert [row[:2] for row in await stage.port_rows(port)] == [("ACTIVE", "ACTIVE")], port
        assert (stage.s1, port, stage.vlan) in stage.members
    assert {call[0] for call in stage.driven} == {SAVE, RETRY}


async def test_a_rank_that_changes_while_a_pass_waits_deadlocks_nobody(makers, schema, stage):
    """The first pass waits for the older row, held by a claim on its way. The younger row is
    recorded ACTIVE meanwhile, which ranks it first, and a second pass locks the port's rows."""
    older, younger = sorted((uuid.uuid4(), uuid.uuid4()))
    await stage.owes(P1, id=older)
    await stage.owes(P1, await stage.beside_n1(stage.vlan, older=False), id=younger)
    names = [f"{n}{schema[-12:]}" for n in ("x", "y")]
    engines = [engine_on(PG_DSN, schema, name) for name in ("holder", *names)]
    gate = Gate()

    async def locks(engine) -> list[uuid.UUID]:
        async with async_sessionmaker(engine)() as s:
            rows = await live_rows_of_port(
                s, uuid.UUID(stage.a), uuid.UUID(stage.s1), P1, lock=True
            )
            return [row.id for row in rows]

    async def waiting(name) -> None:
        asked = text(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE application_name = :app AND wait_event_type = 'Lock'"
        )
        async with asyncio.timeout(WAIT_SECONDS):
            while True:
                async with makers[0]() as s:
                    if await s.scalar(asked, {"app": name}):
                        return
                await asyncio.sleep(0.02)

    try:
        async with gate.sessions(engines[0])() as holder:
            claim = asyncio.create_task(_claiming(older, WiringRowClaims())(holder))
            await asyncio.wait_for(gate.inside.wait(), WAIT_SECONDS)
            first = asyncio.create_task(locks(engines[1]))
            await waiting(names[0])
            async with makers[1]() as s:
                await s.execute(
                    update(L2PortAssignment)
                    .where(L2PortAssignment.id == younger)
                    .values(status="ACTIVE", intended="ACTIVE")
                )
                await s.commit()
            second = asyncio.create_task(locks(engines[2]))
            await waiting(names[1])
            gate.proceed.set()
            await asyncio.wait_for(claim, WAIT_SECONDS)
            answers = await asyncio.wait_for(asyncio.gather(first, second), WAIT_SECONDS)
        assert answers == [[younger, older]] * 2
    finally:
        gate.proceed.set()
        for engine in engines:
            await engine.dispose()
