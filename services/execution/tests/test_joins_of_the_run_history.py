"""Migration 0036 writes a membership row for each port whose join only the run history
records (WIRE-LEDGER-23). The cases are in _run_history_rows.py, which the live-Postgres
suite runs too."""

import logging

import pytest
from app.database import Base
from app.services.l2_membership_service import LANDED_JOIN_PENDING_REMOVAL
from app.services.nats_consumer import NON_RETRYABLE_REASON_PREFIXES
from app.services.wiring_retry_service import is_retryable_failure
from app.services.wiring_settle import SETTLED_BY_HAND_PREFIX
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests import _run_history_rows as history

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)


@pytest.fixture
async def stage():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield history.RunHistoryStage(async_sessionmaker(test_engine, expire_on_commit=False))
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.mark.parametrize("case", history.TAKEN_UP)
async def test_which_ports_get_a_row(stage, case):
    await history.taken_up(stage, case)


@pytest.mark.parametrize(
    ("since", "removed"),
    [(True, False), (False, False), (False, True)],
    ids=["after_the_join", "before_it", "before_it_and_removed_since"],
)
async def test_a_port_whose_row_an_admin_settled_is_out_of_the_number(stage, since, removed):
    await history.a_row_settled_by_hand(stage, since=since, removed=removed)


@pytest.mark.parametrize("case", list(history.ANOTHERS))
async def test_which_rows_of_another_reservation_hold_the_port(stage, case):
    await history.a_row_of_another_reservation(stage, case)


async def test_a_port_a_row_names_is_left_as_it_is(stage):
    await history.a_port_a_row_names_is_left(stage)


@pytest.mark.parametrize("released", [False, True], ids=["active", "released"])
@pytest.mark.parametrize("ended", [False, True], ids=["live", "ended"])
async def test_the_row_joins_or_removes(stage, ended, released):
    await history.the_direction(stage, ended=ended, released=released)


@pytest.mark.parametrize("ended", [False, True], ids=["live", "ended"])
async def test_the_retry_finishes_the_rows(stage, ended):
    await history.the_retry_finishes_the_rows(stage, ended=ended)


@pytest.mark.parametrize("case", history.NAMED)
async def test_the_allocation_named_is_one_that_reaches_the_switch(stage, case):
    await history.the_allocation_named(stage, case)


@pytest.mark.parametrize("same", [False, True], ids=["another", "the_newest"])
async def test_a_pending_join_on_a_released_allocation_does_not_hide_the_port(stage, same):
    await history.a_pending_join_that_holds_nothing(stage, same=same)


@pytest.mark.parametrize("nil", [False, True], ids=["none_before", "one_before"])
async def test_a_port_owing_two_removals_keeps_one_pending_join(stage, nil):
    await history.one_pending_join_is_left(stage, nil=nil)


@pytest.mark.parametrize(
    "row", [{"status": "ACTIVE"}, {"status": "FAILED", "intended": "RELEASED"}], ids=["in", "owed"]
)
async def test_a_row_on_no_allocation_becomes_the_pending_join(stage, row, caplog):
    with caplog.at_level(logging.INFO):
        await history.a_row_on_no_allocation(stage, **row)
    counts = [
        (r.to_join, r.to_remove, r.without_allocation)
        for r in caplog.records
        if getattr(r, "action", "") == "l2_rows_written_from_runs"
    ]
    assert counts == [(1, 1, 0), (0, 0, 0)]


async def test_an_ended_reservation_gets_no_pending_join(stage):
    await history.an_ended_reservation_gets_no_join(stage)


@pytest.mark.parametrize("pinned", [False, True], ids=["retryable", "pinned"])
async def test_a_pending_join_of_an_ended_reservation_owes_its_removal(stage, pinned):
    await history.a_pending_join_of_an_ended_reservation(stage, pinned=pinned)


@pytest.mark.parametrize("claimed", [True, False], ids=["claim_live", "claim_over"])
async def test_a_join_on_no_allocation_is_settled_after_the_upgrade_and_the_end(stage, claimed):
    await history.a_claimed_join_on_no_allocation(stage, claimed=claimed)


async def test_a_claimed_join_of_a_live_reservation_is_joined_after_the_upgrade(stage):
    await history.a_claimed_join_of_a_live_reservation(stage)


def test_both_reasons_are_ones_the_retry_drives():
    assert history.REMOVAL == LANDED_JOIN_PENDING_REMOVAL
    assert is_retryable_failure(history.JOIN) and is_retryable_failure(history.REMOVAL)
    assert history.migration.PINNED_PREFIXES == NON_RETRYABLE_REASON_PREFIXES
    assert history.migration.SETTLED_PREFIX == SETTLED_BY_HAND_PREFIX


async def test_a_join_turned_into_a_removal_is_counted(stage, caplog):
    """With no run in the history: the count is of the rows, not of the runs."""
    await stage.seed_n1()
    await stage.seed_row(history.P1, status="FAILED", last_error="boom")
    await stage.freeze()
    with caplog.at_level(logging.INFO):
        await stage.migrate()
    (line,) = [r for r in caplog.records if getattr(r, "action", "") == "l2_rows_written_from_runs"]
    assert (line.to_join, line.to_remove, line.without_allocation) == (0, 1, 0)


async def test_a_join_turned_is_counted_beside_the_rows_written(stage, caplog):
    """P1's pending join is turned, and P2's row is written: two rows owe a removal."""
    await stage.seed_n1()
    await stage.seed_row(history.P1, status="FAILED", last_error="boom")
    await stage.run_row("add_to_vlan", port=history.P2)
    await stage.freeze()
    with caplog.at_level(logging.INFO):
        await stage.migrate()
    (line,) = [r for r in caplog.records if getattr(r, "action", "") == "l2_rows_written_from_runs"]
    assert (line.to_join, line.to_remove, line.without_allocation) == (0, 2, 0)


async def test_the_counts_are_logged(stage, caplog):
    await stage.seed_n1()
    await stage.run_row("add_to_vlan")
    await stage.run_row("add_to_vlan", port="0/1/9", vlan=77)
    with caplog.at_level(logging.INFO):
        await stage.migrate()
    (line,) = [r for r in caplog.records if getattr(r, "action", "") == "l2_rows_written_from_runs"]
    assert (line.to_join, line.to_remove, line.without_allocation) == (1, 0, 1)
