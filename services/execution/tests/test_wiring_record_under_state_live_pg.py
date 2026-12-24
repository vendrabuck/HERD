"""A record of a build and the freeze of its reservation, one after the other, on Postgres.

Every record of a build reads the reservation's `reservation_wiring_state` row under a share
lock held to its commit (`hold_wiring_state`, WIRE-LEDGER-4), and the freeze updates the same
row. So a freeze follows a record that read the wiring as not frozen, and the terminal
teardown then reads that record's row; and a record follows a freeze, and is then written as a
pending release. SQLite has no row lock, so the order is only visible here.

Each test holds one side at its commit, starts the other, and goes on once the other side has
either finished or is waiting for a lock the first side's connection holds
(`pg_blocking_pids`). No sleep decides an outcome, and every wait is bounded. The second half
drives a retry batch whose rows share a port: each release is checked at its own call
(WIRE-LEDGER-16).

The seeding, the driver seams, and the snapshot of every other reservation's rows are those of
test_wiring_retry_claim_race_live_pg.py, whose module docstring gives the environment contract
and the rules for a used ledger.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
import pytest_asyncio
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.route_assignment import RouteAssignment
from app.services.l1_assignment_service import (
    active_assignments_for_reservation,
    freeze_reservation_wiring,
    record_l1_connect,
    record_l1_failed,
    stamp_last_applied,
)
from app.services.l2_membership_service import (
    active_memberships_for_reservation,
    record_l2_membership_active,
)
from app.services.route_service import get_route_assignments, record_route_active
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._wiring_record_stage import (
    LEDGER,
    NEW,
    OLD,
    PORTS,
    STATE_ROW,
    TWO_ROWS,
    WRITERS,
    Stage,
    a_build_is_recorded_during_the_login,
    one_tick_drives_a_build_and_a_release,
    removal,
    seed,
    write,
)
from tests.test_wiring_retry_claim_race_live_pg import COORDINATION_TIMEOUT, SWITCH_ID, _cleanup

_PG = pg_live_target()
PG_DSN = _PG.dsn


pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def scratch():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)
    async with scratch_schema(PG_DSN, Base.metadata, "wiring_record") as schema:
        yield schema


@pytest.fixture
async def session_factory(scratch):
    engine = create_async_engine(
        PG_DSN, connect_args={"server_settings": {"search_path": scratch}}, pool_size=30
    )
    await assert_connected_schema(engine, scratch)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


class _HeldAtCommit:
    """`work(db)` started on the stage in a session of its own whose commit
    number `at` waits for `go`, with everything it writes already sent."""

    def __init__(self, stage, work, at=1):
        self._db = stage.sessions()
        self.at_commit, self.go = asyncio.Event(), asyncio.Event()
        real_commit = self._db.commit

        async def _commit():
            nonlocal at
            at -= 1
            if at != 0:
                await real_commit()
                return
            await self._db.flush()
            self.at_commit.set()
            await self.go.wait()
            await real_commit()

        self._db.commit = _commit

        async def _run():
            async with self._db:
                self.pid = await self._db.scalar(text("select pg_backend_pid()"))
                return await work(self._db)

        self.task = stage.start(_run())

    async def held(self):
        """Wait until the work is at its commit."""
        reached = asyncio.create_task(self.at_commit.wait())
        await asyncio.wait(
            {reached, self.task}, timeout=COORDINATION_TIMEOUT, return_when=asyncio.FIRST_COMPLETED
        )
        if not self.at_commit.is_set():
            reached.cancel()
            if self.task.done():
                self.task.result()
            pytest.fail("the held side never reached its commit")
        return self

    async def finish(self):
        self.go.set()
        return await asyncio.wait_for(self.task, COORDINATION_TIMEOUT)


async def _finished_or_waiting_for(session_factory, task, pid) -> str:
    """Go on once `task` has finished, or a connection waits for a lock `pid` holds."""
    async with asyncio.timeout(COORDINATION_TIMEOUT), session_factory() as probe:
        while not task.done():
            waiting = await probe.scalar(
                text(
                    "select count(*) from pg_stat_activity where :pid = any(pg_blocking_pids(pid))"
                ),
                {"pid": pid},
            )
            await probe.rollback()
            if waiting:
                return "waiting"
            await asyncio.sleep(0.005)
    task.result()
    return "finished"


@pytest.mark.asyncio
@pytest.mark.parametrize("state_row", STATE_ROW.values(), ids=STATE_ROW.keys())
@pytest.mark.parametrize("writer", WRITERS)
async def test_the_end_of_a_reservation_follows_a_record_that_read_it_as_not_ended(
    session_factory, writer, state_row
):
    """The record has read the wiring state and is at its commit; the reservation ends. The
    freeze waits for the commit, the teardown reads the row, and what was built is removed,
    once, by the teardown itself."""
    layer, before = WRITERS[writer]
    async with Stage(session_factory) as stage:
        allocation_id = await seed(session_factory, stage.res, layer, before, state_row)
        record = _HeldAtCommit(
            stage, lambda db: write(db, writer, stage.res, allocation_id), at=1 if state_row else 2
        )
        await record.held()
        end = stage.start(stage.end())
        met = await _finished_or_waiting_for(session_factory, end, record.pid)
        written = await record.finish()
        await asyncio.wait_for(end, COORDINATION_TIMEOUT)
        assert (written.status, written.intended) == (
            "FAILED" if "failure" in writer else "ACTIVE",
            "ACTIVE",
        )
        assert await stage.rows(layer) == [("RELEASED", "RELEASED")]
        assert stage.calls == removal(writer)
        assert met == "waiting"


@pytest.mark.asyncio
@pytest.mark.parametrize("state_row", STATE_ROW.values(), ids=STATE_ROW.keys())
@pytest.mark.parametrize("writer", WRITERS)
async def test_a_record_that_follows_the_freeze_is_a_pending_release(
    session_factory, writer, state_row
):
    """The freeze is at its commit; a build is recorded. The record waits for the freeze, and
    the row it writes is a pending release, which the next tick drives, once."""
    layer, before = WRITERS[writer]
    async with Stage(session_factory) as stage:
        allocation_id = await seed(session_factory, stage.res, layer, before, state_row)
        freeze = _HeldAtCommit(stage, lambda db: freeze_reservation_wiring(db, stage.res))
        await freeze.held()

        async def _record():
            async with session_factory() as db:
                return await write(db, writer, stage.res, allocation_id)

        record = stage.start(_record())
        met = await _finished_or_waiting_for(session_factory, record, freeze.pid)
        await freeze.finish()
        written = await asyncio.wait_for(record, COORDINATION_TIMEOUT)
        assert (written.status, written.intended) == ("FAILED", "RELEASED")
        assert (await stage.tick())["released"] == 1
        assert await stage.rows(layer) == [("RELEASED", "RELEASED")]
        assert stage.calls == removal(writer)
        assert met == "waiting"


@pytest.mark.asyncio
@pytest.mark.parametrize("state_row", STATE_ROW.values(), ids=STATE_ROW.keys())
async def test_two_records_and_a_freeze_end_in_order(session_factory, state_row):
    """Two records of one reservation, on two ledgers, and its freeze. Both records reach
    their commits together, also when the first of them had to insert the state row. The
    freeze waits for both, and the teardown reads both."""
    async with Stage(session_factory) as stage:
        allocation_id = await seed(session_factory, stage.res, "l2", None, state_row)
        first = _HeldAtCommit(
            stage,
            lambda db: write(db, "l1 connect, new row", stage.res, None),
            at=1 if state_row else 2,
        )
        await first.held()
        second = _HeldAtCommit(
            stage, lambda db: write(db, "l2 join, new row", stage.res, allocation_id)
        )
        await second.held()
        end = stage.start(stage.end())
        assert await _finished_or_waiting_for(session_factory, end, first.pid) == "waiting"
        await first.finish()
        assert await _finished_or_waiting_for(session_factory, end, second.pid) == "waiting"
        await second.finish()
        await asyncio.wait_for(end, COORDINATION_TIMEOUT)
        assert await stage.rows("l1") == await stage.rows("l2") == [("RELEASED", "RELEASED")]
        assert sorted(stage.calls) == sorted(
            removal("l1 connect, new row") + removal("l2 join, new row")
        )


_ACTIVE_READS = {
    L1ConnectionAssignment: active_assignments_for_reservation,
    L2PortAssignment: active_memberships_for_reservation,
    RouteAssignment: get_route_assignments,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("state_row", STATE_ROW.values(), ids=STATE_ROW.keys())
async def test_records_stamps_and_freezes_at_once_all_finish(session_factory, state_row):
    """Two reservations, each with records on every ledger, a pair both of them record, a
    version stamp, and two freezes, all started together, twelve times. Every one finishes (a
    deadlock would raise in one of them), and no row is ACTIVE that a read made right after
    the freeze did not answer."""
    async with Stage(session_factory) as stage:
        for _round in range(12):
            pair = [uuid.uuid4(), uuid.uuid4()]
            allocations = {
                res: await seed(session_factory, res, "l2", None, state_row) for res in pair
            }
            seen: dict = {}

            async def _in_a_session(work, res):
                async with session_factory() as db:
                    return await work(db, res)

            async def _freeze_and_read(db, res):
                await freeze_reservation_wiring(db, res)
                seen.setdefault(res, []).append(
                    {row.id for read in _ACTIVE_READS.values() for row in await read(db, str(res))}
                )

            work = [
                lambda db, res: record_l1_connect(db, res, SWITCH_ID, "0/0/31", "0/0/32"),
                lambda db, res: record_l1_connect(db, res, SWITCH_ID, *PORTS),
                lambda db, res: record_l1_failed(
                    db, res, SWITCH_ID, "0/0/31", "0/0/32", 3, "timeout", intended="ACTIVE"
                ),
                lambda db, res: record_l2_membership_active(
                    db, res, allocations[res], SWITCH_ID, "0/0/33"
                ),
                lambda db, res: record_l2_membership_active(
                    db, res, allocations[res], SWITCH_ID, "0/0/34"
                ),
                lambda db, res: record_route_active(db, res, SWITCH_ID, NEW),
                lambda db, res: record_route_active(db, res, SWITCH_ID, OLD),
                lambda db, res: stamp_last_applied(db, res, 3),
                _freeze_and_read,
                _freeze_and_read,
            ]
            try:
                async with asyncio.timeout(COORDINATION_TIMEOUT):
                    await asyncio.gather(*(_in_a_session(w, res) for w in work for res in pair))
                async with session_factory() as db:
                    for res in pair:
                        recorded = {
                            row.id
                            for read in _ACTIVE_READS.values()
                            for row in await read(db, str(res))
                        }
                        assert all(recorded <= read for read in seen[res])
            finally:
                for res in pair:
                    await _cleanup(session_factory, res)
        assert stage.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("again", ["the same record", "after the pin moved"])
@pytest.mark.parametrize("writer", WRITERS)
async def test_a_record_holds_the_wiring_state_no_longer_than_itself(
    session_factory, writer, again
):
    """The session a pass records in stays open for the pass's next driver call. Once the
    record has answered, also when it wrote nothing (its row is ACTIVE already, or its pin
    holds other routes, or none), another connection takes the state row at once."""
    layer, before = WRITERS[writer]
    async with Stage(session_factory) as stage:
        allocation_id = await seed(session_factory, stage.res, layer, before, True)
        async with session_factory() as db:
            for turn in range(3):
                if turn == 1 and again == "after the pin moved":
                    async with session_factory() as other:
                        for row in await other.scalars(
                            select(LEDGER[layer]).where(LEDGER[layer].reservation_id == stage.res)
                        ):
                            row.status = row.intended = "RELEASED"
                        await other.commit()
                await write(db, writer, stage.res, allocation_id)
                async with session_factory() as other:
                    await other.execute(
                        select(ReservationWiringState)
                        .where(ReservationWiringState.reservation_id == stage.res)
                        .with_for_update(nowait=True)
                    )
                    await other.rollback()


# --- A retried release is checked at its own call (WIRE-LEDGER-16) ------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["build", "release"])
@pytest.mark.parametrize("rows", TWO_ROWS)
async def test_a_release_in_a_batch_is_checked_at_its_own_call(session_factory, rows, first):
    layer, number = TWO_ROWS[rows]
    await one_tick_drives_a_build_and_a_release(session_factory, layer, first, number)


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["tick", "manual", "redrive"])
@pytest.mark.parametrize("recorded", [True, False], ids=["a build on the port", "no build"])
@pytest.mark.parametrize("rows", TWO_ROWS)
async def test_a_retried_release_is_checked_after_the_switch_login(
    session_factory, rows, recorded, channel
):
    layer, number = TWO_ROWS[rows]
    await a_build_is_recorded_during_the_login(
        session_factory, layer, recorded, channel, number=number
    )
