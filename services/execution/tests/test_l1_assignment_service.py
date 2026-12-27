"""Tests for l1_assignment_service.py: the L1 applied-state projection.

ADR 0007 Decision 4 (issue #345 P3b phase 1). Covers the ACTIVE-row insert, the
RELEASED flip, port-pair canonicalization, the active-unique IntegrityError race
(pinned the way the vlan tests pin theirs), FAILED rows not blocking a new claim,
the frozen setter, and the migration backfill reconstruction helper.
"""

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.services import l1_assignment_service as svc
from app.services.l1_assignment_service import (
    all_assignments_for_reservation,
    canonical_port_pair,
    freeze_reservation_wiring,
    pair_needs_release,
    park_stale_l1_build,
    record_l1_connect,
    record_l1_failed,
    release_l1_connection,
    stamp_last_applied,
)
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._migration_module import load_migration

compute_backfill_assignments = load_migration(
    "0014_l1_connection_assignments"
).compute_backfill_assignments
compute_intended_for_failed_rows = load_migration(
    "0016_l1_connection_assignments_intended"
).compute_intended_for_failed_rows

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def db():
    async with TestSessionLocal() as session:
        yield session


# --- canonical_port_pair ---


def test_canonical_port_pair_orders_deterministically():
    assert canonical_port_pair("0/0/2", "0/0/1") == ("0/0/1", "0/0/2")
    assert canonical_port_pair("0/0/1", "0/0/2") == ("0/0/1", "0/0/2")


def test_canonical_port_pair_both_orders_collide():
    """The two directed orders of one physical pair map to the same tuple."""
    assert canonical_port_pair("A", "B") == canonical_port_pair("B", "A")


# --- record_l1_connect ---


@pytest.mark.asyncio
async def test_record_connect_inserts_active_row(db):
    rid = uuid.uuid4()
    switch = uuid.uuid4()

    row = await record_l1_connect(db, rid, switch, "0/0/1", "0/0/2")
    assert row is not None
    assert row.status == "ACTIVE"
    assert row.intended == "ACTIVE"
    assert row.reservation_id == rid
    assert row.switch_device_id == switch
    assert (row.port_a, row.port_b) == ("0/0/1", "0/0/2")
    assert row.attempts == 0
    assert row.physical_connection_id is None
    assert row.released_at is None


@pytest.mark.asyncio
async def test_record_connect_reusable_failed_flip_sets_intended_active(db):
    """Reusing a reservation's own FAILED row (any prior intended) flips intended ACTIVE.

    Covers the case where the row was previously FAILED with intended RELEASED (a
    stuck teardown) and this reservation now wants the pair connected again: the
    reuse flip must not leave a stale RELEASED intended on an ACTIVE row.
    """
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    failed = await record_l1_failed(
        db, rid, switch, "0/0/1", "0/0/2", attempts=2, last_error="boom", intended="RELEASED"
    )
    assert failed.intended == "RELEASED"

    row = await record_l1_connect(db, rid, switch, "0/0/1", "0/0/2")
    assert row.id == failed.id
    assert row.status == "ACTIVE"
    assert row.intended == "ACTIVE"
    assert row.last_error is None


@pytest.mark.asyncio
async def test_record_connect_canonicalizes_reversed_order(db):
    rid = uuid.uuid4()
    switch = uuid.uuid4()

    row = await record_l1_connect(db, rid, switch, "0/0/2", "0/0/1")
    assert (row.port_a, row.port_b) == ("0/0/1", "0/0/2")


@pytest.mark.asyncio
async def test_record_connect_reversed_order_is_idempotent(db):
    """A redelivery in the reversed port order finds the existing ACTIVE row."""
    rid = uuid.uuid4()
    switch = uuid.uuid4()

    first = await record_l1_connect(db, rid, switch, "0/0/1", "0/0/2")
    second = await record_l1_connect(db, rid, switch, "0/0/2", "0/0/1")

    assert second.id == first.id
    rows = (await db.execute(select(L1ConnectionAssignment))).scalars().all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_partial_unique_index_blocks_duplicate_active_insert(db):
    """The DB is the final arbiter against two live cross-connects on one pair."""
    switch = uuid.uuid4()
    db.add(
        L1ConnectionAssignment(
            reservation_id=uuid.uuid4(),
            switch_device_id=switch,
            port_a="A",
            port_b="B",
            status="ACTIVE",
        )
    )
    await db.commit()

    db.add(
        L1ConnectionAssignment(
            reservation_id=uuid.uuid4(),
            switch_device_id=switch,
            port_a="A",
            port_b="B",
            status="ACTIVE",
        )
    )
    with pytest.raises(IntegrityError):
        await db.commit()
    await db.rollback()


def test_failed_created_at_index_covers_the_retry_sweep_query():
    """due_failed_rows filters status='FAILED' and orders by created_at (issue

    #390): the partial index must exist, cover created_at, and restrict itself
    to FAILED rows on both backends, the same way uq_l1_active_per_switch_pair
    is exercised for its own partial predicate above.
    """
    indexes = {ix.name: ix for ix in L1ConnectionAssignment.__table__.indexes}
    index = indexes["ix_l1_connection_assignments_failed_created_at"]

    assert [c.name for c in index.columns] == ["created_at"]
    assert str(index.dialect_options["sqlite"]["where"]) == "status = 'FAILED'"
    assert str(index.dialect_options["postgresql"]["where"]) == "status = 'FAILED'"


@pytest.mark.asyncio
async def test_failed_row_does_not_block_new_active_claim(db):
    """The unique predicate is ACTIVE-only, so a FAILED row never blocks a claim."""
    switch = uuid.uuid4()
    db.add(
        L1ConnectionAssignment(
            reservation_id=uuid.uuid4(),
            switch_device_id=switch,
            port_a="A",
            port_b="B",
            status="FAILED",
        )
    )
    await db.commit()

    row = await record_l1_connect(db, uuid.uuid4(), switch, "A", "B")
    assert row is not None
    assert row.status == "ACTIVE"

    actives = (
        (
            await db.execute(
                select(L1ConnectionAssignment).where(
                    L1ConnectionAssignment.switch_device_id == switch,
                    L1ConnectionAssignment.status == "ACTIVE",
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(actives) == 1


# --- record_l1_failed vs concurrent winners (issue #412) ---


@pytest.mark.asyncio
async def test_failed_record_never_downgrades_active_row(db):
    """A stale failure must not clobber a row a concurrent writer flipped ACTIVE.

    The issue #412 race: the in-flight apply's completion records its failure
    AFTER a manual retry already reconnected the pair. The failure is stale by
    definition (the winner proved the pair connects), so the row stays ACTIVE
    and attempts stays untouched (an ACTIVE row is immutable to failure
    writers; inflating attempts would push a healthy pair toward the retry
    cap).
    """
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    winner = await record_l1_connect(db, rid, switch, "p1", "p2")
    assert winner.status == "ACTIVE"
    attempts_before = winner.attempts

    row = await record_l1_failed(
        db, rid, switch, "p1", "p2", attempts=3, last_error="stale apply failure", intended="ACTIVE"
    )
    assert row.id == winner.id
    assert row.status == "ACTIVE"
    assert row.attempts == attempts_before
    assert row.last_error != "stale apply failure"
    assert row.intended == "ACTIVE", "intended must not be mutated by the refused write"


@pytest.mark.asyncio
async def test_failed_release_direction_does_flip_an_active_row(db):
    """The #412 guard is scoped to the BUILD direction; a genuine RELEASE-direction
    failure against an ACTIVE row is not a race and must flip it FAILED.

    An ACTIVE row is the normal, expected starting state of a disconnect that
    failed (the pair is still genuinely connected): recording that as a
    retryable FAILED row with intended RELEASED is the entire point of issue
    #369, and record_l1_failed must not treat it the same as a stale connect
    failure racing a winner.
    """
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    active = await record_l1_connect(db, rid, switch, "p1", "p2")
    assert active.status == "ACTIVE"

    row = await record_l1_failed(
        db, rid, switch, "p1", "p2", attempts=1, last_error="disconnect boom", intended="RELEASED"
    )
    assert row.id == active.id
    assert row.status == "FAILED"
    assert row.intended == "RELEASED"
    assert row.attempts == 1
    assert row.last_error == "disconnect boom"


@pytest.mark.asyncio
async def test_failed_record_accumulates_attempts_on_failed_row(db):
    """Repeat failures upsert the same row and ACCUMULATE attempts (phase 4 cap)."""
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    first = await record_l1_failed(
        db, rid, switch, "p1", "p2", attempts=3, last_error="boom 1", intended="ACTIVE"
    )
    second = await record_l1_failed(
        db, rid, switch, "p1", "p2", attempts=1, last_error="boom 2", intended="ACTIVE"
    )
    assert second.id == first.id
    assert second.status == "FAILED"
    assert second.attempts == 4
    assert second.last_error == "boom 2"


@pytest.mark.asyncio
async def test_failed_record_creates_fresh_row_when_none_exists(db):
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    row = await record_l1_failed(
        db, rid, switch, "p1", "p2", attempts=3, last_error="boom", intended="ACTIVE"
    )
    assert row.status == "FAILED"
    assert row.attempts == 3
    assert row.last_error == "boom"
    assert row.intended == "ACTIVE"


# --- release_l1_connection ---


@pytest.mark.asyncio
async def test_release_flips_active_to_released(db):
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    await record_l1_connect(db, rid, switch, "0/0/1", "0/0/2")

    released = await release_l1_connection(db, rid, switch, "0/0/1", "0/0/2")
    assert released is not None
    assert released.status == "RELEASED"
    assert released.intended == "RELEASED"
    assert released.released_at is not None


@pytest.mark.asyncio
async def test_release_flips_retried_failed_row_to_released(db):
    """A retry-driven disconnect success flips a FAILED-intended-RELEASED row in
    place, the release-side mirror of record_l1_connect's reusable-FAILED flip.

    Without this broadened match, a retry that successfully disconnects a
    previously-FAILED release would leave the row stuck FAILED forever: the
    original release_l1_connection only matched status == ACTIVE.
    """
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    await record_l1_connect(db, rid, switch, "p1", "p2")
    failed = await record_l1_failed(
        db, rid, switch, "p1", "p2", attempts=1, last_error="boom", intended="RELEASED"
    )
    assert failed.status == "FAILED"

    released = await release_l1_connection(db, rid, switch, "p1", "p2")
    assert released is not None
    assert released.id == failed.id
    assert released.status == "RELEASED"
    assert released.intended == "RELEASED"
    assert released.last_error is None, "the resolved failure message must not linger"


@pytest.mark.asyncio
async def test_release_matches_reversed_port_order(db):
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    await record_l1_connect(db, rid, switch, "0/0/1", "0/0/2")

    released = await release_l1_connection(db, rid, switch, "0/0/2", "0/0/1")
    assert released is not None
    assert released.status == "RELEASED"


@pytest.mark.asyncio
async def test_release_frees_the_pair_for_a_new_claim(db):
    """After release the pair can be claimed ACTIVE again (index is ACTIVE-only)."""
    rid1 = uuid.uuid4()
    switch = uuid.uuid4()
    await record_l1_connect(db, rid1, switch, "A", "B")
    await release_l1_connection(db, rid1, switch, "A", "B")

    row = await record_l1_connect(db, uuid.uuid4(), switch, "A", "B")
    assert row is not None
    assert row.status == "ACTIVE"


@pytest.mark.asyncio
async def test_release_no_matching_active_row_is_noop(db):
    released = await release_l1_connection(db, uuid.uuid4(), uuid.uuid4(), "A", "B")
    assert released is None


# --- pair_needs_release (issue #369 release-direction idempotency gate) -----


@pytest.mark.asyncio
async def test_pair_needs_release_true_for_active_row(db):
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    await record_l1_connect(db, rid, switch, "A", "B")
    assert await pair_needs_release(db, rid, switch, "A", "B") is True


@pytest.mark.asyncio
async def test_pair_needs_release_true_for_failed_intended_released(db):
    """A FAILED row whose intended is RELEASED is still believed live: a release
    retry must not skip it as a no-op (the bug this gate exists to prevent)."""
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    await record_l1_failed(
        db, rid, switch, "A", "B", attempts=1, last_error="boom", intended="RELEASED"
    )
    assert await pair_needs_release(db, rid, switch, "A", "B") is True


@pytest.mark.asyncio
async def test_pair_needs_release_false_for_failed_intended_active(db):
    """A FAILED row whose intended is ACTIVE (a build that never connected) has
    nothing live to release."""
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    await record_l1_failed(
        db, rid, switch, "A", "B", attempts=1, last_error="boom", intended="ACTIVE"
    )
    assert await pair_needs_release(db, rid, switch, "A", "B") is False


@pytest.mark.asyncio
async def test_pair_needs_release_false_when_no_row(db):
    assert await pair_needs_release(db, uuid.uuid4(), uuid.uuid4(), "A", "B") is False


@pytest.mark.asyncio
async def test_pair_needs_release_false_after_released(db):
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    await record_l1_connect(db, rid, switch, "A", "B")
    await release_l1_connection(db, rid, switch, "A", "B")
    assert await pair_needs_release(db, rid, switch, "A", "B") is False


# --- active-unique IntegrityError race ---
#
# Mirrors the vlan tests: a competing connect commits the ACTIVE row for the pair
# first, and the caller's insert trips the partial-unique index, rolls back, and
# returns the winner's row. Because _find_active is keyed on the pair (not the
# reservation), a committed conflict is normally seen by the leading read; to
# exercise the DB-arbitrated except branch deterministically we force only the
# leading read to miss, then let the real DB index reject the insert.


@pytest.fixture
async def shared_engine():
    from sqlalchemy.pool import StaticPool

    engine = create_async_engine(
        "sqlite+aiosqlite:///file::memory:?cache=shared&uri=true",
        connect_args={"uri": True},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


async def _active_pairs(engine, switch) -> list[tuple]:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        result = await s.execute(
            select(L1ConnectionAssignment.port_a, L1ConnectionAssignment.port_b).where(
                L1ConnectionAssignment.switch_device_id == switch,
                L1ConnectionAssignment.status == "ACTIVE",
            )
        )
        return [(r[0], r[1]) for r in result.all()]


def _miss_reads(monkeypatch, misses: set[int]):
    """Patch `_find_active` so its calls numbered in `misses` (from 1) answer no row,
    as a read that ran before a competitor's commit would."""
    real_find = svc._find_active
    calls = {"n": 0}

    async def find(db, s, pa, pb):
        calls["n"] += 1
        if calls["n"] in misses:
            return None
        return await real_find(db, s, pa, pb)

    monkeypatch.setattr(svc, "_find_active", find)
    return calls


async def _seed_active(maker, reservation_id, switch, pa="A", pb="B"):
    async with maker() as competitor:
        row = L1ConnectionAssignment(
            reservation_id=reservation_id,
            switch_device_id=switch,
            port_a=pa,
            port_b=pb,
            status="ACTIVE",
        )
        competitor.add(row)
        await competitor.commit()
        return row.id


@pytest.mark.asyncio
async def test_record_connect_loses_race_to_its_own_reservation_returns_the_winner(
    shared_engine, monkeypatch
):
    """A racing connect of the SAME reservation (a redelivered event) claims the pair
    first; our insert trips the active-unique index, we roll back, and we return the
    winner's committed row, leaving exactly one ACTIVE row and no second record."""
    maker = async_sessionmaker(shared_engine, expire_on_commit=False)
    switch = uuid.uuid4()
    res = uuid.uuid4()
    winner_id = await _seed_active(maker, res, switch)
    _miss_reads(monkeypatch, {1})

    async with maker() as session:
        row = await record_l1_connect(session, res, switch, "A", "B")

    assert row is not None and row.id == winner_id
    assert await _active_pairs(shared_engine, switch) == [("A", "B")]
    async with maker() as s:
        assert len((await s.execute(select(L1ConnectionAssignment))).scalars().all()) == 1


@pytest.mark.asyncio
async def test_a_connect_that_loses_its_insert_to_another_reservation_supersedes_it(
    shared_engine, monkeypatch
):
    """Issue #2026, the insert path: another reservation's connect of the pair commits
    after our read, and our insert trips the active-unique index. Our connect proved the
    pair after it, so the record runs once more from the read: the winner's row is
    superseded RELEASED, as WIRE-LEDGER-11 does for any other reservation's row, and our
    reservation records its OWN ACTIVE row. Before, the winner's row was returned and
    our reservation recorded none (the adoption #461 removed from the supersede path).
    A row of another key is unchanged."""
    maker = async_sessionmaker(shared_engine, expire_on_commit=False)
    switch = uuid.uuid4()
    winner_res = uuid.uuid4()
    loser_res = uuid.uuid4()
    winner_id = await _seed_active(maker, winner_res, switch)
    other_key = await _seed_active(maker, winner_res, switch, "C", "D")
    calls = _miss_reads(monkeypatch, {1})

    async with maker() as session:
        row = await record_l1_connect(session, loser_res, switch, "A", "B")

    assert row is not None
    assert (row.reservation_id, row.status) == (loser_res, "ACTIVE")
    assert calls["n"] == 3, "the lost insert's re-read, then one more record from the read"
    async with maker() as s:
        winner = await s.get(L1ConnectionAssignment, winner_id)
        assert (winner.status, winner.intended) == ("RELEASED", "RELEASED")
        assert (await s.get(L1ConnectionAssignment, other_key)).status == "ACTIVE"
    assert sorted(await _active_pairs(shared_engine, switch)) == [("A", "B"), ("C", "D")]


@pytest.mark.asyncio
async def test_a_connect_that_loses_its_insert_twice_records_nothing_and_logs_it(
    shared_engine, monkeypatch, caplog
):
    """The retry is bounded: when the second insert also loses to another reservation's
    row, the record ends there, returns the pair's ACTIVE row as it is (that row is left
    ACTIVE), writes no row for our reservation, and logs one WARNING line with the
    action `l1_connect_insert_lost_twice`."""
    import logging

    maker = async_sessionmaker(shared_engine, expire_on_commit=False)
    switch = uuid.uuid4()
    winner_res = uuid.uuid4()
    loser_res = uuid.uuid4()
    winner_id = await _seed_active(maker, winner_res, switch)
    calls = _miss_reads(monkeypatch, {1, 3})

    with caplog.at_level(logging.INFO, logger="app.services.l1_assignment_service"):
        async with maker() as session:
            row = await record_l1_connect(session, loser_res, switch, "A", "B")

    assert row is not None and row.id == winner_id
    assert calls["n"] == 4
    async with maker() as s:
        rows = (await s.execute(select(L1ConnectionAssignment))).scalars().all()
    assert [(r.id, r.status) for r in rows] == [(winner_id, "ACTIVE")]
    lost = [
        r for r in caplog.records if getattr(r, "action", None) == "l1_connect_insert_lost_twice"
    ]
    assert [r.levelname for r in lost] == ["WARNING"]


def _moves_before_reads(monkeypatch, maker, misses: set[int], moves: dict):
    """Like `_miss_reads`, and before the call numbered n reads, `moves[n]` (row id,
    status, intended) is committed on its own session: the row moved by its own
    reservation between this connect's commit and its re-read."""
    real_find = svc._find_active
    calls = {"n": 0}

    async def find(db, s, pa, pb):
        calls["n"] += 1
        move = moves.get(calls["n"])
        if move is not None:
            row_id, status, intended = move
            async with maker() as other:
                row = await other.get(L1ConnectionAssignment, row_id)
                row.status, row.intended = status, intended
                if status == "FAILED":
                    row.attempts, row.last_error = 1, "boom"
                await other.commit()
        if calls["n"] in misses:
            return None
        return await real_find(db, s, pa, pb)

    monkeypatch.setattr(svc, "_find_active", find)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "intended"),
    [("FAILED", "RELEASED"), ("RELEASED", "RELEASED")],
    ids=["failed_disconnect", "disconnected"],
)
async def test_a_connect_whose_lost_insert_finds_no_active_row_records_its_own(
    shared_engine, monkeypatch, caplog, status, intended
):
    """Review of #2102, must-fix 2. Our insert loses to another reservation's ACTIVE row
    committed after our read, and before our re-read that row leaves ACTIVE (its own
    failed disconnect wrote it FAILED intended RELEASED, or a successful one RELEASED).
    The re-read finds no ACTIVE row for the pair, and the record still runs once more
    from the read: our reservation records its own ACTIVE row, the other row keeps
    what its reservation wrote, and no `l1_connect_insert_lost_twice` line is logged.
    A row left FAILED intended RELEASED beside ours is then WIRE-LEDGER-16's to settle."""
    import logging

    maker = async_sessionmaker(shared_engine, expire_on_commit=False)
    switch = uuid.uuid4()
    winner_res = uuid.uuid4()
    loser_res = uuid.uuid4()
    winner_id = await _seed_active(maker, winner_res, switch)
    calls = _moves_before_reads(monkeypatch, maker, {1}, {2: (winner_id, status, intended)})

    with caplog.at_level(logging.INFO, logger="app.services.l1_assignment_service"):
        async with maker() as session:
            row = await record_l1_connect(session, loser_res, switch, "A", "B")

    assert row is not None
    assert (row.reservation_id, row.status, row.intended) == (loser_res, "ACTIVE", "ACTIVE")
    assert calls["n"] == 3, "the lost insert's re-read, then one more record from the read"
    async with maker() as s:
        winner = await s.get(L1ConnectionAssignment, winner_id)
    assert (winner.status, winner.intended) == (status, intended)
    assert await _active_pairs(shared_engine, switch) == [("A", "B")]
    assert not [
        r for r in caplog.records if getattr(r, "action", None) == "l1_connect_insert_lost_twice"
    ]


@pytest.mark.asyncio
async def test_a_connect_whose_second_lost_insert_finds_no_active_row_logs_it(
    shared_engine, monkeypatch, caplog
):
    """The bound holds when the winner is gone: the first insert loses and its re-read
    finds the winner moved, the record runs once more, that second insert loses to a
    third reservation's ACTIVE row its read missed, and that row too has left ACTIVE by
    the second re-read. The record ends there: None is returned, our
    reservation writes no row, and one WARNING line with the action
    `l1_connect_insert_lost_twice` says the pair's ACTIVE row is gone."""
    import logging

    maker = async_sessionmaker(shared_engine, expire_on_commit=False)
    switch = uuid.uuid4()
    first_res, third_res, loser_res = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    first_id = await _seed_active(maker, first_res, switch)
    third = {}
    real_moves = {2: (first_id, "FAILED", "RELEASED")}

    async def _third_joins():
        third["id"] = await _seed_active(maker, third_res, switch)
        real_moves[4] = (third["id"], "RELEASED", "RELEASED")

    calls = _moves_before_reads(monkeypatch, maker, {1, 3}, real_moves)
    patched = svc._find_active

    async def find(db, s, pa, pb):
        if calls["n"] == 2:
            # The third reservation's connect commits before the read the record runs
            # once more from, which misses it (call 3), as a read before that commit.
            await _third_joins()
        return await patched(db, s, pa, pb)

    monkeypatch.setattr(svc, "_find_active", find)

    with caplog.at_level(logging.INFO, logger="app.services.l1_assignment_service"):
        async with maker() as session:
            row = await record_l1_connect(session, loser_res, switch, "A", "B")

    assert row is None
    assert calls["n"] == 4
    async with maker() as s:
        rows = (await s.execute(select(L1ConnectionAssignment))).scalars().all()
    assert sorted((r.reservation_id == loser_res, r.status) for r in rows) == [
        (False, "FAILED"),
        (False, "RELEASED"),
    ]
    lost = [
        r for r in caplog.records if getattr(r, "action", None) == "l1_connect_insert_lost_twice"
    ]
    assert [r.levelname for r in lost] == ["WARNING"]
    assert "the pair's ACTIVE row is gone" in lost[0].getMessage()


# --- all_assignments_for_reservation ---


@pytest.mark.asyncio
async def test_all_assignments_returns_every_status_oldest_first(db):
    """Unlike active_assignments_for_reservation, no status filter is applied: an
    ACTIVE row, a RELEASED row, and a FAILED row for the same reservation all come
    back, ordered oldest-created first.

    The rows are inserted in one order and given explicit, distinct created_at
    values in another (SQLite stores created_at to the second, so rows written in
    one test tie and an unordered read would return insertion order anyway)."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import update

    rid = uuid.uuid4()
    switch = uuid.uuid4()
    active = await record_l1_connect(db, rid, switch, "0/0/1", "0/0/2")
    released = await record_l1_connect(db, rid, switch, "0/0/3", "0/0/4")
    await release_l1_connection(db, rid, switch, "0/0/3", "0/0/4")
    failed = await record_l1_failed(
        db, rid, switch, "0/0/5", "0/0/6", attempts=1, last_error="boom", intended="ACTIVE"
    )
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for row_id, offset in ((released.id, 2), (failed.id, 0), (active.id, 1)):
        await db.execute(
            update(L1ConnectionAssignment)
            .where(L1ConnectionAssignment.id == row_id)
            .values(created_at=base + timedelta(minutes=offset))
        )
    await db.commit()

    rows = await all_assignments_for_reservation(db, rid)
    assert [r.id for r in rows] == [failed.id, active.id, released.id]
    assert {r.status for r in rows} == {"ACTIVE", "RELEASED", "FAILED"}


@pytest.mark.asyncio
async def test_all_assignments_empty_for_unknown_reservation(db):
    assert await all_assignments_for_reservation(db, uuid.uuid4()) == []


# --- freeze_reservation_wiring ---


@pytest.mark.asyncio
async def test_freeze_inserts_row_when_absent(db):
    rid = uuid.uuid4()
    row = await freeze_reservation_wiring(db, rid)
    assert row.reservation_id == rid
    assert row.frozen is True
    assert row.last_applied_fork_version is None


@pytest.mark.asyncio
async def test_freeze_is_idempotent(db):
    rid = uuid.uuid4()
    await freeze_reservation_wiring(db, rid)
    await freeze_reservation_wiring(db, rid)

    rows = (await db.execute(select(ReservationWiringState))).scalars().all()
    assert len(rows) == 1
    assert rows[0].frozen is True


# --- compute_backfill_assignments (migration reconstruction) ---


def _run(reservation_id, device_id, action, status, port_a, port_b, ts):
    return SimpleNamespace(
        reservation_id=reservation_id,
        device_id=device_id,
        action=action,
        status=status,
        port_a=port_a,
        port_b=port_b,
        created_at=ts,
    )


def test_backfill_reconstructs_active_from_success_connect():
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    runs = [_run(rid, switch, "connect_ports", "SUCCESS", "0/0/2", "0/0/1", 1)]

    out = compute_backfill_assignments(runs)
    assert out == [
        {
            "reservation_id": rid,
            "switch_device_id": switch,
            "port_a": "0/0/1",
            "port_b": "0/0/2",
        }
    ]


def test_backfill_ignores_failed_connect():
    runs = [_run(uuid.uuid4(), uuid.uuid4(), "connect_ports", "FAILURE", "A", "B", 1)]
    assert compute_backfill_assignments(runs) == []


def test_backfill_excludes_pair_disconnected_after_connect():
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    runs = [
        _run(rid, switch, "connect_ports", "SUCCESS", "A", "B", 1),
        _run(rid, switch, "disconnect_ports", "SUCCESS", "A", "B", 2),
    ]
    assert compute_backfill_assignments(runs) == []


def test_backfill_reconnect_after_disconnect_is_live():
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    runs = [
        _run(rid, switch, "connect_ports", "SUCCESS", "A", "B", 1),
        _run(rid, switch, "disconnect_ports", "SUCCESS", "A", "B", 2),
        _run(rid, switch, "connect_ports", "SUCCESS", "A", "B", 3),
    ]
    out = compute_backfill_assignments(runs)
    assert out == [
        {"reservation_id": rid, "switch_device_id": switch, "port_a": "A", "port_b": "B"}
    ]


def test_backfill_dedupes_to_one_row_per_pair():
    """Two SUCCESS connects on one pair yield a single reconstructed row.

    This is why a migration rerun cannot duplicate: the helper is keyed on the
    canonical (switch, pair), and the migration also skips already-ACTIVE pairs.
    """
    switch = uuid.uuid4()
    later = uuid.uuid4()
    runs = [
        _run(uuid.uuid4(), switch, "connect_ports", "SUCCESS", "A", "B", 1),
        _run(later, switch, "connect_ports", "SUCCESS", "B", "A", 2),
    ]
    out = compute_backfill_assignments(runs)
    assert len(out) == 1
    assert out[0]["reservation_id"] == later  # latest connect owns the live pair


def test_backfill_skips_run_without_reservation():
    switch = uuid.uuid4()
    runs = [_run(None, switch, "connect_ports", "SUCCESS", "A", "B", 1)]
    assert compute_backfill_assignments(runs) == []


def test_backfill_empty_runs_yields_nothing():
    assert compute_backfill_assignments([]) == []


# --- compute_intended_for_failed_rows (migration 0016 reconstruction, issue #369) ---


def _failed_row(row_id, reservation_id, switch_id, port_a, port_b):
    return SimpleNamespace(
        id=row_id,
        reservation_id=reservation_id,
        switch_device_id=switch_id,
        port_a=port_a,
        port_b=port_b,
    )


def test_backfill_intended_no_matching_run_defaults_active():
    row_id = uuid.uuid4()
    row = _failed_row(row_id, uuid.uuid4(), uuid.uuid4(), "A", "B")
    assert compute_intended_for_failed_rows([row], []) == {row_id: "ACTIVE"}


def test_backfill_intended_connect_run_yields_active():
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    row_id = uuid.uuid4()
    row = _failed_row(row_id, rid, switch, "A", "B")
    runs = [_run(rid, switch, "connect_ports", "FAILED", "A", "B", 1)]
    assert compute_intended_for_failed_rows([row], runs) == {row_id: "ACTIVE"}


def test_backfill_intended_disconnect_run_yields_released():
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    row_id = uuid.uuid4()
    row = _failed_row(row_id, rid, switch, "A", "B")
    # The run's own status is FAILED (that failed disconnect is WHY the row is
    # FAILED); compute_intended_for_failed_rows considers it regardless, unlike
    # compute_backfill_assignments which only trusts SUCCESS runs.
    runs = [_run(rid, switch, "disconnect_ports", "FAILED", "A", "B", 1)]
    assert compute_intended_for_failed_rows([row], runs) == {row_id: "RELEASED"}


def test_backfill_intended_uses_most_recent_run():
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    row_id = uuid.uuid4()
    row = _failed_row(row_id, rid, switch, "A", "B")
    runs = [
        _run(rid, switch, "connect_ports", "SUCCESS", "A", "B", 1),
        _run(rid, switch, "disconnect_ports", "FAILED", "A", "B", 2),
    ]
    assert compute_intended_for_failed_rows([row], runs) == {row_id: "RELEASED"}


def test_backfill_intended_matches_reversed_port_order():
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    row_id = uuid.uuid4()
    # The row is stored canonical (A, B); the run recorded the reversed order.
    row = _failed_row(row_id, rid, switch, "A", "B")
    runs = [_run(rid, switch, "disconnect_ports", "FAILED", "B", "A", 1)]
    assert compute_intended_for_failed_rows([row], runs) == {row_id: "RELEASED"}


def test_backfill_intended_scoped_by_reservation():
    """A run for a DIFFERENT reservation on the same switch/pair must not leak in."""
    switch = uuid.uuid4()
    row_id = uuid.uuid4()
    row = _failed_row(row_id, uuid.uuid4(), switch, "A", "B")
    other_reservation_run = _run(uuid.uuid4(), switch, "disconnect_ports", "FAILED", "A", "B", 1)
    assert compute_intended_for_failed_rows([row], [other_reservation_run]) == {row_id: "ACTIVE"}


def test_backfill_intended_multiple_rows_independent():
    switch = uuid.uuid4()
    rid_a, rid_b = uuid.uuid4(), uuid.uuid4()
    row_a_id, row_b_id = uuid.uuid4(), uuid.uuid4()
    row_a = _failed_row(row_a_id, rid_a, switch, "A", "B")
    row_b = _failed_row(row_b_id, rid_b, switch, "C", "D")
    runs = [
        _run(rid_a, switch, "connect_ports", "FAILED", "A", "B", 1),
        _run(rid_b, switch, "disconnect_ports", "FAILED", "C", "D", 1),
    ]
    assert compute_intended_for_failed_rows([row_a, row_b], runs) == {
        row_a_id: "ACTIVE",
        row_b_id: "RELEASED",
    }


def test_backfill_intended_empty_rows_yields_nothing():
    runs = [_run(uuid.uuid4(), uuid.uuid4(), "connect_ports", "SUCCESS", "A", "B", 1)]
    assert compute_intended_for_failed_rows([], runs) == {}


# --- record-time freeze re-check and cross-reservation supersession (issue #461) ---


@pytest.mark.asyncio
async def test_record_connect_frozen_parks_failed_intended_released(db):
    """A build that lands after the wiring freeze is parked FAILED intended RELEASED
    (the record-time analogue of the #412 guard): recording it ACTIVE would strand
    live switch config the terminal teardown has already snapshotted past."""
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    db.add(ReservationWiringState(reservation_id=rid, frozen=True))
    await db.commit()

    row = await record_l1_connect(db, rid, switch, "0/0/2", "0/0/1")
    assert row.status == "FAILED"
    assert row.intended == "RELEASED"
    assert row.last_error == svc.FROZEN_BUILD_PENDING_RELEASE
    assert (row.port_a, row.port_b) == ("0/0/1", "0/0/2"), "parked in canonical order"
    assert row.attempts == 0

    active = (
        (
            await db.execute(
                select(L1ConnectionAssignment).where(L1ConnectionAssignment.status == "ACTIVE")
            )
        )
        .scalars()
        .all()
    )
    assert active == [], "no ACTIVE row may exist for a frozen reservation's build"
    # The parked reason is hardware-retryable so the release channel sweeps it.
    from app.services.wiring_retry_service import is_retryable_failure

    assert is_retryable_failure(row.last_error) is True


@pytest.mark.asyncio
async def test_record_connect_frozen_reuses_failed_row_and_keeps_attempts(db):
    """The retry-tick interleaving shape: the FAILED build row that was being retried is
    parked in place (same row, intended flipped to RELEASED) and attempts do NOT
    inflate: the release direction has not failed yet."""
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    failed = await record_l1_failed(
        db, rid, switch, "0/0/1", "0/0/2", attempts=2, last_error="boom", intended="ACTIVE"
    )
    await db.merge(ReservationWiringState(reservation_id=rid, frozen=True))
    await db.commit()

    row = await record_l1_connect(db, rid, switch, "0/0/1", "0/0/2")
    assert row.id == failed.id, "the same row is parked, not a parallel row"
    assert row.status == "FAILED"
    assert row.intended == "RELEASED"
    assert row.attempts == 2
    assert row.last_error == svc.FROZEN_BUILD_PENDING_RELEASE


@pytest.mark.asyncio
async def test_record_connect_frozen_short_circuits_own_active_row_unchanged(db):
    """A redelivery for a pair this reservation already holds ACTIVE stays a pure
    idempotent no-op even when frozen: no new state transition happened in this call,
    so there is nothing to park (the row predates the freeze and the teardown saw it)."""
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    first = await record_l1_connect(db, rid, switch, "0/0/1", "0/0/2")
    await db.merge(ReservationWiringState(reservation_id=rid, frozen=True))
    await db.commit()

    again = await record_l1_connect(db, rid, switch, "0/0/1", "0/0/2")
    assert again.id == first.id
    assert again.status == "ACTIVE"


@pytest.mark.asyncio
async def test_record_connect_supersedes_stale_cross_reservation_active_row(db):
    """Issue #461 secondary: a successful connect proves the pair, so another
    reservation's stale ACTIVE row on the same (switch, canonical pair) is flipped
    RELEASED and THIS reservation records its own ACTIVE row. The pre-#461 adoption of
    the stale row left the new reservation with no ledger row, so its own teardown
    released nothing and the leak propagated to every later booking of the pair."""
    stale_res = uuid.uuid4()
    new_res = uuid.uuid4()
    switch = uuid.uuid4()
    stale = await record_l1_connect(db, stale_res, switch, "0/0/1", "0/0/2")
    assert stale.status == "ACTIVE"

    row = await record_l1_connect(db, new_res, switch, "0/0/2", "0/0/1")
    assert row is not None
    assert row.reservation_id == new_res, "the new reservation records its OWN row"
    assert row.status == "ACTIVE"

    await db.refresh(stale)
    assert stale.status == "RELEASED"
    assert stale.intended == "RELEASED"
    assert stale.released_at is not None

    active = (
        (
            await db.execute(
                select(L1ConnectionAssignment).where(L1ConnectionAssignment.status == "ACTIVE")
            )
        )
        .scalars()
        .all()
    )
    assert [r.reservation_id for r in active] == [new_res], "exactly one ACTIVE row remains"


@pytest.mark.asyncio
@pytest.mark.parametrize("move", ["failed_disconnect", "disconnect"])
async def test_a_supersede_leaves_a_row_its_own_reservation_moved_after_the_read(
    shared_engine, monkeypatch, caplog, move
):
    """Issue #2026, WIRE-LEDGER-11: the supersede changes another reservation's row only
    while it is still ACTIVE, the state it was read in. Reservation A's row R is read
    ACTIVE by B's connect; before B writes, A's own failed disconnect commits R FAILED
    intended RELEASED (its attempts and reason), or A's successful disconnect commits R
    RELEASED with its own `released_at`. B leaves R exactly as A wrote it, logs that it
    skipped the supersede (action `l1_supersede_skipped_row_moved`, not the WARNING of a
    supersede), and still records its own ACTIVE row. A row of another key is unchanged.
    Fails with the status compare removed (R is written RELEASED, or its `released_at`
    is stamped again)."""
    import logging
    from datetime import datetime, timezone

    maker = async_sessionmaker(shared_engine, expire_on_commit=False)
    switch = uuid.uuid4()
    res_a = uuid.uuid4()
    res_b = uuid.uuid4()
    r_id = await _seed_active(maker, res_a, switch)
    other_key = await _seed_active(maker, res_a, switch, "C", "D")
    a_released_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    real_find = svc._find_active

    async def find_then_a_moves(db, s, pa, pb):
        row = await real_find(db, s, pa, pb)
        async with maker() as other:
            r = await other.get(L1ConnectionAssignment, r_id)
            if move == "failed_disconnect":
                r.status, r.intended, r.attempts, r.last_error = "FAILED", "RELEASED", 2, "boom"
            else:
                r.status, r.intended, r.released_at = "RELEASED", "RELEASED", a_released_at
            await other.commit()
        monkeypatch.setattr(svc, "_find_active", real_find)
        return row

    monkeypatch.setattr(svc, "_find_active", find_then_a_moves)
    with caplog.at_level(logging.INFO, logger="app.services.l1_assignment_service"):
        async with maker() as session:
            row = await record_l1_connect(session, res_b, switch, "B", "A")

    assert (row.reservation_id, row.status, row.port_a, row.port_b) == (
        res_b,
        "ACTIVE",
        "A",
        "B",
    )
    async with maker() as s:
        r = await s.get(L1ConnectionAssignment, r_id)
        if move == "failed_disconnect":
            assert (r.status, r.intended, r.attempts, r.last_error, r.released_at) == (
                "FAILED",
                "RELEASED",
                2,
                "boom",
                None,
            )
        else:
            assert (r.status, r.intended) == ("RELEASED", "RELEASED")
            assert r.released_at.replace(tzinfo=None) == a_released_at.replace(tzinfo=None)
        assert (await s.get(L1ConnectionAssignment, other_key)).status == "ACTIVE"
    skipped = [
        r for r in caplog.records if getattr(r, "action", None) == "l1_supersede_skipped_row_moved"
    ]
    assert len(skipped) == 1
    assert not any("Superseding stale ACTIVE L1 row" in r.getMessage() for r in caplog.records)


# --- stamp_last_applied ---


@pytest.mark.asyncio
async def test_stamp_last_applied_inserts_row_when_absent(db):
    rid = uuid.uuid4()
    row = await stamp_last_applied(db, rid, 3)
    assert row.reservation_id == rid
    assert row.last_applied_fork_version == 3
    assert row.frozen is False


@pytest.mark.asyncio
async def test_stamp_last_applied_advances_existing_row(db):
    rid = uuid.uuid4()
    await stamp_last_applied(db, rid, 2)
    row = await stamp_last_applied(db, rid, 5)
    assert row.last_applied_fork_version == 5

    rows = (await db.execute(select(ReservationWiringState))).scalars().all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_stamp_last_applied_never_regresses(db):
    """A stale replay carrying a lower fork_version must not lower the marker."""
    rid = uuid.uuid4()
    await stamp_last_applied(db, rid, 7)
    row = await stamp_last_applied(db, rid, 4)
    assert row.last_applied_fork_version == 7


@pytest.mark.asyncio
async def test_stamp_last_applied_advances_a_row_another_session_inserted(db):
    """Another writer's row lands after this session opened and before its stamp: the
    upsert's conflict branch raises that row's marker to ours, and there is still one
    row for the reservation (issue #2107: one compare-and-swap statement, no read
    first)."""
    rid = uuid.uuid4()
    async with TestSessionLocal() as competitor:
        competitor.add(ReservationWiringState(reservation_id=rid, last_applied_fork_version=1))
        await competitor.commit()

    row = await stamp_last_applied(db, rid, 9)

    assert row.reservation_id == rid
    assert row.last_applied_fork_version == 9
    rows = (await db.execute(select(ReservationWiringState))).scalars().all()
    assert len(rows) == 1, "the upsert must not leave two rows for one reservation"
    assert rows[0].last_applied_fork_version == 9


@pytest.mark.asyncio
async def test_stamp_last_applied_sets_a_row_whose_marker_is_null(db):
    """A row with no marker (the freeze path creates one) takes the first stamp."""
    rid = uuid.uuid4()
    db.add(ReservationWiringState(reservation_id=rid, last_applied_fork_version=None))
    await db.commit()

    row = await stamp_last_applied(db, rid, 2)

    assert row.last_applied_fork_version == 2


@pytest.mark.asyncio
async def test_stamp_last_applied_keeps_frozen_and_frozen_at(db):
    """The stamp writes the marker only: a frozen row stays frozen with its time."""
    rid = uuid.uuid4()
    frozen_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    db.add(
        ReservationWiringState(
            reservation_id=rid, last_applied_fork_version=1, frozen=True, frozen_at=frozen_at
        )
    )
    await db.commit()

    row = await stamp_last_applied(db, rid, 4)

    assert (row.last_applied_fork_version, row.frozen) == (4, True)
    assert row.frozen_at.replace(tzinfo=timezone.utc) == frozen_at


@pytest.mark.asyncio
async def test_freeze_loses_race_flips_winners_row_frozen(db):
    """Mirrors the stamp_last_applied race: the leading read misses the row, a
    concurrent writer's commit lands on the same primary key before our own
    commit, our commit trips IntegrityError, we roll back, re-read, and flip the
    winner's row frozen instead of raising or leaving it unfrozen."""
    rid = uuid.uuid4()
    real_execute = db.execute
    calls = {"n": 0}

    async def execute_miss_once(*args, **kwargs):
        if calls["n"] == 0:
            calls["n"] += 1
            async with TestSessionLocal() as competitor:
                competitor.add(ReservationWiringState(reservation_id=rid, frozen=False))
                await competitor.commit()
            return await real_execute(
                select(ReservationWiringState).where(
                    ReservationWiringState.reservation_id == uuid.UUID(int=0)
                )
            )
        return await real_execute(*args, **kwargs)

    db.execute = execute_miss_once
    row = await freeze_reservation_wiring(db, rid)

    assert row.reservation_id == rid
    assert row.frozen is True

    rows = (await real_execute(select(ReservationWiringState))).scalars().all()
    assert len(rows) == 1
    assert rows[0].frozen is True


# --- park_stale_l1_build ---


@pytest.mark.asyncio
async def test_park_stale_build_missing_row_returns_none(db):
    assert await park_stale_l1_build(db, uuid.uuid4(), "gone") is None


@pytest.mark.asyncio
async def test_park_stale_build_non_failed_row_left_untouched(db):
    """An ACTIVE row is not FAILED, so it is returned as-is: a concurrent writer
    already proved the pair connects and must not be parked RELEASED."""
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    active = await record_l1_connect(db, rid, switch, "0/0/1", "0/0/2")
    assert active.status == "ACTIVE"

    row = await park_stale_l1_build(db, active.id, "build intent gone")
    assert row.id == active.id
    assert row.status == "ACTIVE"
    assert row.intended == "ACTIVE", "an ACTIVE row must not be parked RELEASED"


@pytest.mark.asyncio
async def test_park_stale_build_flips_failed_intended_released(db):
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    failed = await record_l1_failed(
        db, rid, switch, "0/0/1", "0/0/2", attempts=3, last_error="boom", intended="ACTIVE"
    )
    assert failed.status == "FAILED"
    assert failed.intended == "ACTIVE"

    row = await park_stale_l1_build(db, failed.id, "build intent gone")
    assert row.status == "FAILED"
    assert row.intended == "RELEASED"
    assert row.attempts == 0, "attempts reset so the pending disconnect is not near the retry cap"
    assert row.last_error == "build intent gone"


# --- _row_get dict branch ---


def test_row_get_reads_dict_rows():
    """compute_backfill_assignments and compute_intended_for_failed_rows accept dict
    rows as well as attribute objects; _row_get's dict branch is exercised only by a
    plain-dict row."""
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    run = {
        "reservation_id": rid,
        "device_id": switch,
        "action": "connect_ports",
        "status": "SUCCESS",
        "port_a": "A",
        "port_b": "B",
        "created_at": 1,
    }
    out = compute_backfill_assignments([run])
    assert out == [
        {
            "reservation_id": rid,
            "switch_device_id": switch,
            "port_a": "A",
            "port_b": "B",
        }
    ]


# --- _strictly_after via compute_backfill_assignments (None-timestamp edges) ---
#
# _strictly_after is only actually CALLED once a dict entry already exists for the
# key (the first entry short-circuits on `prev is None`), so these need a SECOND
# run against the same pair to force the comparison itself to execute.


def test_backfill_none_created_at_does_not_replace_a_real_incumbent():
    """A second connect with a None created_at is never treated as strictly after
    the first (real-timestamp) connect: _strictly_after(None, real) hits the
    `a is None: return False` branch, so the incumbent (real, non-None) entry is
    kept as the live owner."""
    rid = uuid.uuid4()
    later_rid = uuid.uuid4()
    switch = uuid.uuid4()
    runs = [
        _run(rid, switch, "connect_ports", "SUCCESS", "A", "B", 1),
        _run(later_rid, switch, "connect_ports", "SUCCESS", "A", "B", None),
    ]
    out = compute_backfill_assignments(runs)
    assert len(out) == 1
    assert out[0]["reservation_id"] == rid, "the None-timestamp entry must not win"


def test_backfill_real_timestamp_beats_none_incumbent():
    """A second connect with a real timestamp DOES replace a None-timestamp
    incumbent: _strictly_after(real, None) hits the `b is None: return True`
    branch, so a real event always wins over an unset one."""
    rid = uuid.uuid4()
    later_rid = uuid.uuid4()
    switch = uuid.uuid4()
    runs = [
        _run(rid, switch, "connect_ports", "SUCCESS", "A", "B", None),
        _run(later_rid, switch, "connect_ports", "SUCCESS", "A", "B", 1),
    ]
    out = compute_backfill_assignments(runs)
    assert len(out) == 1
    assert out[0]["reservation_id"] == later_rid, "the real-timestamp entry must win"


# --- compute_backfill_assignments / compute_intended_for_failed_rows: skip branches ---


def test_backfill_assignments_skips_unrecognized_action():
    runs = [_run(uuid.uuid4(), uuid.uuid4(), "reboot_switch", "SUCCESS", "A", "B", 1)]
    assert compute_backfill_assignments(runs) == []


def test_backfill_assignments_skips_run_missing_switch_id():
    runs = [_run(uuid.uuid4(), None, "connect_ports", "SUCCESS", "A", "B", 1)]
    assert compute_backfill_assignments(runs) == []


def test_backfill_assignments_skips_run_missing_port():
    runs = [_run(uuid.uuid4(), uuid.uuid4(), "connect_ports", "SUCCESS", None, "B", 1)]
    assert compute_backfill_assignments(runs) == []


def test_backfill_intended_skips_unrecognized_action():
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    row_id = uuid.uuid4()
    row = _failed_row(row_id, rid, switch, "A", "B")
    runs = [_run(rid, switch, "reboot_switch", "SUCCESS", "A", "B", 1)]
    assert compute_intended_for_failed_rows([row], runs) == {row_id: "ACTIVE"}


def test_backfill_intended_skips_run_missing_switch_id():
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    row_id = uuid.uuid4()
    row = _failed_row(row_id, rid, switch, "A", "B")
    runs = [_run(rid, None, "connect_ports", "SUCCESS", "A", "B", 1)]
    assert compute_intended_for_failed_rows([row], runs) == {row_id: "ACTIVE"}


@pytest.mark.asyncio
async def test_stamp_last_applied_does_not_lower_a_higher_value_another_session_wrote():
    """The compare-and-swap is decided against the committed row: a higher marker
    another session committed is left alone by a lower stamp."""
    from app.services.l1_assignment_service import stamp_last_applied

    rid = uuid.uuid4()
    async with TestSessionLocal() as session:
        session.add(ReservationWiringState(reservation_id=rid, last_applied_fork_version=9))
        await session.commit()

    async with TestSessionLocal() as session:
        row = await stamp_last_applied(session, rid, 3)

    assert row.last_applied_fork_version == 9, "a lower stamp must not regress the winner's value"


def test_backfill_none_created_at_does_not_supersede_a_real_prior_timestamp():
    """_strictly_after(None, <real timestamp>) is False (line: `if a is None: return
    False`): a later-iterated run with no created_at must not be treated as newer
    than an already-tracked real-timestamped run of the same action on the same
    pair, so the earlier real timestamp is kept as the latest connect."""
    rid = uuid.uuid4()
    switch = uuid.uuid4()
    runs = [
        _run(rid, switch, "connect_ports", "SUCCESS", "A", "B", 5),
        _run(rid, switch, "connect_ports", "SUCCESS", "A", "B", None),
    ]
    out = compute_backfill_assignments(runs)
    assert len(out) == 1, "the pair is still live; a None-timestamp rerun must not drop it"
    assert out[0]["reservation_id"] == rid


@pytest.mark.asyncio
async def test_all_assignments_for_reservation_returns_every_status_oldest_first(db):
    """all_assignments_for_reservation backs the wiring-status surface: it applies no
    status filter (ACTIVE, RELEASED, and FAILED rows all come back) and orders by
    created_at ascending, unlike active_assignments_for_reservation."""
    from app.services.l1_assignment_service import all_assignments_for_reservation

    rid = uuid.uuid4()
    other_rid = uuid.uuid4()
    switch = uuid.uuid4()

    active = await record_l1_connect(db, rid, switch, "0/0/1", "0/0/2")
    failed = await record_l1_failed(
        db, rid, switch, "0/0/3", "0/0/4", attempts=1, last_error="boom", intended="ACTIVE"
    )
    # A different reservation's row must not leak in.
    await record_l1_connect(db, other_rid, switch, "0/0/5", "0/0/6")

    rows = await all_assignments_for_reservation(db, rid)

    assert [r.id for r in rows] == [active.id, failed.id]
    assert {r.status for r in rows} == {"ACTIVE", "FAILED"}
