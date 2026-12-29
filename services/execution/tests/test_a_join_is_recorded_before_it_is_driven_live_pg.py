"""Postgres-live proof that a join is recorded before it is driven and that one function
decides when a VLAN number is released (WIRE-L2-9, WIRE-VLAN-4).

Proven with the real functions on PostgreSQL 16:

  - every combination of join, interruption, and releasing pass of _started_join_stage.py, and
    random histories of _join_histories.py: a number is held until its last port is out, and
    then released;
  - a join's start beside a release of its allocation, in both orders, the second party seen
    waiting on the allocation's row lock: the start wins and the allocation is kept, or the
    release wins and the add is not driven;
  - a start beside the freeze of its reservation, in both orders, the second seen waiting on
    the wiring state: the freeze's teardown reads the started row, or nothing is started;
  - two replicas that start one port at once: one drives it, and one row records it, whether
    the port had a row or not;
  - a save and the retry tick on two engines over one database, many ports: each port is
    driven once.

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

import pytest
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services.l1_assignment_service import freeze_reservation_wiring, hold_wiring_state
from app.services.l2_join_start import start_l2_join
from app.services.vlan_service import release_allocation_if_orphaned
from app.services.wiring_claim import WiringRowClaims
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tests._held_allocation_stage import P1
from tests._join_histories import HistoryStage
from tests._started_join_stage import (
    FAULTS,
    JOINS,
    PASSES,
    JoinStage,
    interrupted_join_then_a_release,
)

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


WAIT_SECONDS = 30
# The retry tick selects no row with this many attempts, whatever the configured cap.
ABOVE_THE_CAP = 1_000_000


def _engine(schema: str, name: str = ""):
    return create_async_engine(
        PG_DSN,
        connect_args={
            "server_settings": {
                "search_path": schema,
                "lock_timeout": "20s",
                "application_name": name or schema,
            }
        },
    )


@pytest.fixture
async def schema():
    async with scratch_schema(PG_DSN, Base.metadata, "started_join") as name:
        yield name


async def _seed_foreign(sessions) -> uuid.UUID:
    foreign = uuid.uuid4()
    async with sessions() as s:
        va = VlanAssignment(
            reservation_id=foreign,
            fabric_id=uuid.uuid4(),
            vlan_id=300,
            switch_device_ids=[],
            defined_switch_ids=[],
            created_switch_ids=[],
            status="ACTIVE",
        )
        s.add(va)
        await s.flush()
        for port, status, intended in (("9", "ACTIVE", "ACTIVE"), ("8", "FAILED", "RELEASED")):
            s.add(
                L2PortAssignment(
                    reservation_id=foreign,
                    vlan_assignment_id=va.id,
                    switch_device_id=uuid.uuid4(),
                    port=port,
                    status=status,
                    intended=intended,
                    attempts=ABOVE_THE_CAP,
                )
            )
        await s.commit()
    return foreign


async def _rows(sessions, reservation) -> list[tuple]:
    out: list[tuple] = []
    async with sessions() as s:
        for model in (L2PortAssignment, VlanAssignment):
            rows = await s.execute(
                select(*model.__table__.c)
                .where(model.reservation_id == uuid.UUID(str(reservation)))
                .order_by(model.id)
            )
            out.extend(tuple(map(str, row)) for row in rows)
    return out


@pytest.fixture
async def sessions(schema):
    engine = _engine(schema)
    try:
        await assert_connected_schema(engine, schema)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        foreign = await _seed_foreign(maker)
        before = await _rows(maker, foreign)
        assert len(before) == 3
        yield maker
        assert await _rows(maker, foreign) == before
    finally:
        await engine.dispose()


@pytest.mark.parametrize("name", PASSES)
@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("join", JOINS)
async def test_a_number_is_held_until_its_last_port_is_out(sessions, join, fault, name):
    stage = JoinStage(sessions)
    await interrupted_join_then_a_release(stage, join, fault, name)
    assert stage.broken_rule == []
    assert stage.members == set()
    # A row with a pinned reason is driven by no channel (WIRE-VLAN-4).
    kept = (join, fault) == ("save_beside_a_pinned_row", "start_refused")
    assert await stage.active_numbers() == ([401] if kept else [])


@pytest.mark.parametrize("seed", range(500, 520))
async def test_random_histories_keep_every_number_a_port_is_in_and_no_other(sessions, seed):
    history = HistoryStage(sessions)
    await history.run(seed)
    assert history.broken_rule == [], "\n".join(history.log)
    assert await history.left() == (0, 0, 0), "\n".join(history.log)


# --- the races of a join's start ---


class _Gate:
    """Stops the first commit of a gated session after its writes were sent, its locks held."""

    def __init__(self) -> None:
        self.inside, self.proceed = asyncio.Event(), asyncio.Event()

    def sessions(self, engine):
        gate = self

        class _Gated(AsyncSession):
            async def commit(self):
                if not gate.inside.is_set():
                    await self.flush()
                    gate.inside.set()
                    await asyncio.wait_for(gate.proceed.wait(), WAIT_SECONDS)
                await super().commit()

        return async_sessionmaker(engine, class_=_Gated, expire_on_commit=False)


async def _one_after_the_other(sessions, schema, first, second) -> tuple:
    """`first(session)` is held at its commit until `second(session)`, on an engine of its
    own, is seen waiting on a lock; the answers of both."""
    gate, holder, waiter = _Gate(), _engine(schema, "holder"), _engine(schema, f"w{schema[-12:]}")
    try:
        async with gate.sessions(holder)() as h, async_sessionmaker(waiter)() as w:
            one = asyncio.create_task(first(h))
            await asyncio.wait_for(gate.inside.wait(), WAIT_SECONDS)
            two = asyncio.create_task(second(w))
            async with asyncio.timeout(WAIT_SECONDS):
                while True:
                    async with sessions() as s:
                        waits = await s.scalar(
                            text(
                                "SELECT count(*) FROM pg_stat_activity "
                                "WHERE application_name = :app AND wait_event_type = 'Lock'"
                            ),
                            {"app": f"w{schema[-12:]}"},
                        )
                    if waits:
                        break
                    assert not two.done(), "the second party did not wait"
                    await asyncio.sleep(0.02)
            gate.proceed.set()
            return await asyncio.wait_for(asyncio.gather(one, two), WAIT_SECONDS)
    finally:
        gate.proceed.set()
        await holder.dispose()
        await waiter.dispose()


@pytest.fixture
async def stage(sessions):
    staged = JoinStage(sessions)
    await staged.seed_n1()
    async with sessions() as s:  # so no start commits before it takes its locks
        await hold_wiring_state(s, staged.a)
        await s.commit()
    return staged


def _starting(stage):
    return lambda db: start_l2_join(db, stage.a, stage.n1, stage.s1, P1, claims=WiringRowClaims())


async def test_a_release_waits_for_a_start_and_keeps_the_allocation(sessions, schema, stage):
    started, released = await _one_after_the_other(
        sessions,
        schema,
        _starting(stage),
        lambda db: release_allocation_if_orphaned(db, stage.n1),
    )
    assert started is not None and released is False
    assert await stage.n1_status() == "ACTIVE"
    assert await stage.rows_of(P1) == [("FAILED", "ACTIVE", stage.n1)]


async def test_a_start_waits_for_a_release_and_drives_nothing(sessions, schema, stage):
    released, started = await _one_after_the_other(
        sessions,
        schema,
        lambda db: release_allocation_if_orphaned(db, stage.n1),
        _starting(stage),
    )
    assert released is True and started is None
    assert await stage.n1_status() == "RELEASED"


async def test_a_freeze_waits_for_a_start_and_the_teardown_reads_its_row(sessions, schema, stage):
    started, _state = await _one_after_the_other(
        sessions, schema, _starting(stage), lambda db: freeze_reservation_wiring(db, stage.a)
    )
    assert started is not None
    assert await stage.teardown() == []
    assert await stage.rows_of(P1) == [("FAILED", "RELEASED", stage.n1)]
    assert await stage.n1_status() == "ACTIVE"


async def test_a_start_waits_for_a_freeze_and_starts_nothing(sessions, schema, stage):
    _state, started = await _one_after_the_other(
        sessions, schema, lambda db: freeze_reservation_wiring(db, stage.a), _starting(stage)
    )
    assert started is None
    assert await stage.rows_of(P1) == []


@pytest.mark.parametrize("had_a_row", [False, True])
async def test_two_replicas_that_start_one_port_at_once_drive_it_once(
    sessions, schema, stage, had_a_row
):
    if had_a_row:
        await stage.seed_row(P1, status="FAILED", last_error="boom")
    engines = [_engine(schema) for _ in range(2)]
    ready = asyncio.Barrier(2)

    async def _replica(engine):
        async with async_sessionmaker(engine)() as db:
            await db.scalar(text("SELECT 1"))
            await db.commit()
            await ready.wait()
            return await _starting(stage)(db)

    try:
        answers = await asyncio.wait_for(
            asyncio.gather(*(_replica(e) for e in engines)), WAIT_SECONDS
        )
    finally:
        for engine in engines:
            await engine.dispose()
    assert sum(a is not None for a in answers) == 1
    assert await stage.rows_of(P1) == [("FAILED", "ACTIVE", stage.n1)]


async def test_a_save_and_a_tick_on_two_engines_drive_each_port_once(sessions, schema, stage):
    """Half of the ports have a pending join when the two begin."""
    ports = [f"0/1/{i}" for i in range(24)]
    for port in ports[::2]:
        await stage.seed_row(port, status="FAILED", last_error="boom")
    drives: Counter = Counter()
    real = JoinStage._execute

    def _execute(driver_path, action, context, **kwargs):
        if action == "add_to_vlan":
            drives[kwargs["method_kwargs"]["port"]] += 1
        return real(stage, driver_path, action, context, **kwargs)

    stage._execute = _execute
    engine = _engine(schema)
    replica = JoinStage(async_sessionmaker(engine, expire_on_commit=False))
    replica.__dict__.update({**stage.__dict__, "sessions": replica.sessions})

    async def both(reader):
        from app.services.nats_consumer import _reconcile_l2_memberships
        from app.services.wiring_retry_service import run_wiring_retry_tick

        await asyncio.gather(
            _reconcile_l2_memberships(
                stage.a, stage.wires(*ports), reader.fresh(), stage.factory()
            ),
            run_wiring_retry_tick(replica.factory(), reader=reader),
        )

    try:
        await stage._run(stage.wires(*ports), both)
    finally:
        await engine.dispose()
    assert dict(drives) == dict.fromkeys(ports, 1)
    for port in ports:
        assert await stage.rows_of(port) == [("ACTIVE", "ACTIVE", stage.n1)]
