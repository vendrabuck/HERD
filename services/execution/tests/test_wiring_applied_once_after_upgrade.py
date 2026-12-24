"""An upgrade makes each live reservation's wiring due once (WIRE-LEDGER-22, WIRE-LAG-5).

The ledger step on every case of tests/_wiring_applied_once.py, the version step on every
shape of a wiring state row, a second run, and the downgrade, on in-memory SQLite. The same
on Postgres, with the sweep that follows, is in
test_wiring_applied_once_after_upgrade_live_pg.py.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from app.database import Base
from app.models.execution_run import ExecutionRun
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.services.wiring_lag_sweep import AppliedState, LiveFork, lag_due
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests import _wiring_applied_once as once

engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
Session = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def tables():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _add(*objects) -> None:
    async with Session() as db:
        db.add_all(objects)
        await db.commit()


async def _migrate(step=once.upgrade) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(step)


async def _ledger(lab: once.Lab) -> list[tuple]:
    async with Session() as db:
        rows = [await db.get(L1ConnectionAssignment, row_id) for row_id in lab.row_ids]
    return [
        (
            r.status,
            r.intended,
            r.attempts,
            r.last_error,
            r.created_at,
            r.released_at,
            r.claimed_until,
        )
        for r in rows
    ]


async def _versions() -> dict[uuid.UUID, int | None]:
    async with Session() as db:
        states = (await db.scalars(select(ReservationWiringState))).all()
    return {s.reservation_id: s.last_applied_fork_version for s in states}


@pytest.mark.parametrize("name", once.CASES)
async def test_the_ledger_step_follows_the_recorded_connects(name):
    lab = once.Lab(once.CASES[name])
    await _add(*lab.objects())
    before = await _ledger(lab)
    # SQLite's now() has whole seconds.
    started = datetime.now(timezone.utc).replace(microsecond=0)
    await _migrate()
    after = await _ledger(lab)
    minutes = [
        round((row[4].replace(tzinfo=timezone.utc) - once.T0).total_seconds() / 60) for row in after
    ]
    assert [(row[0], minute) for row, minute in zip(after, minutes)] == lab.case.after
    for old, new in zip(before, after):
        if new[0] == old[0]:
            assert new[:4] == old[:4] and new[5:] == old[5:]
        else:
            assert new[1] == "RELEASED" and new[3] == once.migration.SETTLED_REASON
            assert new[5].replace(tzinfo=timezone.utc) >= started and new[6] is None

    # A second run finds nothing to write in the ledger.
    await _migrate()
    assert await _ledger(lab) == after
    await _migrate(once.downgrade)
    assert await _ledger(lab) == after


@pytest.mark.parametrize("name", once.CASES)
async def test_a_frozen_reservation_is_left_as_it_is(name):
    lab = once.Lab(once.CASES[name], frozen=True)
    await _add(*lab.objects())
    before, versions = await _ledger(lab), await _versions()
    await _migrate()
    assert await _ledger(lab) == before
    assert await _versions() == versions


async def test_a_row_with_no_wiring_state_counts_as_live():
    lab = once.Lab(once.CASES["a_later_connect_of_the_same_reservation"])
    await _add(*[o for o in lab.objects() if not isinstance(o, ReservationWiringState)])
    await _migrate()
    assert [row[0] for row in await _ledger(lab)] == ["RELEASED", "ACTIVE"]
    assert await _versions() == {}


@pytest.mark.parametrize(
    "version, frozen, after, due",
    [(1, False, 0, True), (7, False, 6, True), (None, False, None, True), (7, True, 7, False)],
)
async def test_each_live_version_is_due_once(version, frozen, after, due):
    """`due` is the sweep's own decision for a fork at the version that was applied."""
    res = uuid.uuid4()
    await _add(
        ReservationWiringState(reservation_id=res, last_applied_fork_version=version, frozen=frozen)
    )
    await _migrate()
    assert await _versions() == {res: after}
    fork = LiveFork(res, version or 1, once.T0)
    assert lag_due(fork, AppliedState(after, frozen), once.at(60), 231) is due
    # A frozen reservation is never due, not even for a version it has not applied.
    if frozen:
        later = LiveFork(res, version + 1, once.T0)
        assert not lag_due(later, AppliedState(after, frozen), once.at(60), 231)
    # The downgrade gives nothing back; the version stays one the sweep applies.
    await _migrate(once.downgrade)
    assert await _versions() == {res: after}


async def test_an_empty_schema_is_left_empty():
    await _migrate()
    assert await _versions() == {}


@pytest.mark.parametrize(
    "table, model",
    [
        (once.migration._l1, L1ConnectionAssignment),
        (once.migration._state, ReservationWiringState),
        (once.migration._runs, ExecutionRun),
    ],
    ids=["l1", "state", "runs"],
)
def test_the_migrations_tables_are_the_models(table, model):
    assert table.name == model.__tablename__
    assert set(table.c.keys()) <= set(model.__table__.c.keys())


def test_every_table_is_named_in_the_services_schema(monkeypatch):
    """The suites run with no schema name; an upgrade runs with the service's."""
    monkeypatch.setenv("DB_SCHEMA", "execution")
    loaded = once.load_migration()
    assert {t.schema for t in (loaded._l1, loaded._state, loaded._runs)} == {"execution"}
