"""The wiring lag sweep (issue #2107, WIRE-LAG rules).

Invariant: a change cabling has accepted is applied to the switches without anyone having
to notice, once the upstream answers again, whatever made the pass fail.

- Unit: the lag decision (`lag_due`) over every case, the redelivery window it waits,
  and the listing parse.
- The sweep's choices with the reconcile replaced by a recorder: the cap per tick, the
  fair order, a raising reservation that never stops the others and backs off, a
  transient failure retried at the next tick, an unverified reservation backing off, a
  reservation whose pass slot is taken, a listing that gives no answer (nothing,
  quietly), the memory forgetting a reservation that no longer lags.
- The pass slot at unit level: the sweep's pass tries it before any read and answers
  busy when it is taken; the consumer's pass waits for it and runs inside it.
- Functional, through the real consumer and the real sweep on an in-memory ledger: a
  removed link whose wiring_changed fails five deliveries (the stub upstream fails five
  times, then answers) is dead-lettered with the link still ACTIVE, and the sweep, once
  the window has passed, removes it with no save and no replay and logs one line.
- Cost: on many live reservations with no lag, one listing request per 1,000 forks and
  one state read per 1,000 reservations, nothing else; with many lagging, at most
  `LAG_RECONCILES_PER_TICK` corroborations and reconciles.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import uuid
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from app.config import settings
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.services import nats_consumer, wiring_lag_sweep
from app.services.nats_consumer import (
    WIRING_PASS_APPLIED,
    WIRING_PASS_BUSY,
    WIRING_PASS_STALE,
    WIRING_PASS_UNVERIFIED,
    handle_wiring_changed,
    process_reservation_message,
)
from app.services.wiring.upstream import (
    PermanentEventError,
    ProtectedPortsUnavailable,
    TransientUpstreamError,
)
from app.services.wiring_lag_sweep import (
    LAG_RECONCILES_PER_TICK,
    AppliedState,
    LagSweepMemory,
    LiveFork,
    lag_due,
    redelivery_window_seconds,
    run_wiring_lag_sweep,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._upstream_stub import StubUpstreamReader, always

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


class _Sessions:
    """A get_db_session factory over the in-memory ledger that counts sessions opened."""

    def __init__(self):
        self.opened = 0

    def __call__(self):
        sessions = self

        class _Ctx:
            async def __aenter__(self):
                sessions.opened += 1
                self._session = TestSessionLocal()
                return self._session

            async def __aexit__(self, *args):
                await self._session.close()

        return _Ctx()


NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
WINDOW = 231
OLD = NOW - timedelta(seconds=WINDOW + 60)
CABLING = settings.cabling_service_url
RESERVATIONS = settings.reservations_service_url


# --- the redelivery window and the lag decision -------------------------------------


def test_the_window_is_the_consumers_redelivery_delays_plus_five_ack_waits():
    """1 + 5 + 15 + 60 seconds of nak delays before deliveries 2 to 5, plus five ack
    waits of 30 seconds: the sweep leaves a version to the consumer this long."""
    assert redelivery_window_seconds() == WINDOW


def _fork(version=2, saved_at=OLD, rid=None):
    return LiveFork(rid or uuid.uuid4(), version, saved_at)


@pytest.mark.parametrize(
    "state, version, age, due",
    [
        (None, 2, WINDOW + 1, True),
        (AppliedState(None, False), 2, WINDOW + 1, True),
        (AppliedState(1, False), 2, WINDOW + 1, True),
        (AppliedState(1, False), 5, WINDOW + 1, True),
        (AppliedState(1, False), 2, WINDOW, False),
        (AppliedState(1, False), 2, 0, False),
        (AppliedState(2, False), 2, WINDOW + 1, False),
        (AppliedState(3, False), 2, WINDOW + 1, False),
        (AppliedState(1, True), 2, WINDOW + 1, False),
        (AppliedState(None, True), 2, WINDOW + 1, False),
    ],
    ids=[
        "no-row",
        "row-without-version",
        "one-behind",
        "several-behind",
        "exactly-the-window",
        "just-saved",
        "applied",
        "ahead",
        "frozen",
        "frozen-without-version",
    ],
)
def test_the_lag_decision(state, version, age, due):
    fork = _fork(version, NOW - timedelta(seconds=age))
    assert lag_due(fork, state, NOW, WINDOW) is due


def test_a_fork_whose_stored_time_is_unknown_is_never_due():
    assert lag_due(_fork(saved_at=None), AppliedState(1, False), NOW, WINDOW) is False
    assert lag_due(_fork(saved_at=None), None, NOW, WINDOW) is False


# --- a cabling stand-in over httpx ----------------------------------------------------


class _Upstream:
    """Cabling's listing and reservations' status read, over an httpx MockTransport
    that counts every request by path."""

    def __init__(self, forks, *, status="ACTIVE", listing_status=200, listing_body=None):
        self.forks = forks
        self.status = status
        self.listing_status = listing_status
        self.listing_body = listing_body
        self.requests: list[str] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self._answer))

    def _answer(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(request.url.path)
        if url.startswith(f"{CABLING}/internal/forks"):
            if self.listing_status != 200:
                return httpx.Response(self.listing_status, json={"detail": "down"})
            if self.listing_body is not None:
                return httpx.Response(200, json=self.listing_body)
            skip = int(request.url.params["skip"])
            limit = int(request.url.params["limit"])
            page = self.forks[skip : skip + limit]
            return httpx.Response(
                200,
                json={
                    "reservation_ids": [f["reservation_id"] for f in page],
                    "forks": page,
                    "total": len(self.forks),
                    "skip": skip,
                    "limit": limit,
                },
            )
        if url.startswith(f"{RESERVATIONS}/internal/"):
            return httpx.Response(200, json={"status": self.status})
        return httpx.Response(599)

    def count(self, prefix: str) -> int:
        return sum(1 for path in self.requests if path.startswith(prefix))


def _entry(rid, version=2, saved_at=OLD):
    return {
        "reservation_id": str(rid),
        "latest_fork_version": version,
        "latest_saved_at": saved_at.isoformat() if saved_at is not None else None,
    }


async def _seed_states(*rows):
    async with TestSessionLocal() as s:
        for rid, applied, frozen in rows:
            s.add(
                ReservationWiringState(
                    reservation_id=rid, last_applied_fork_version=applied, frozen=frozen
                )
            )
        await s.commit()


class _Clock:
    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value


class _Recorder:
    """Stands in for reconcile_lagging_wiring: records each call, then answers from
    `outcomes` (an exception is raised), WIRING_PASS_APPLIED by default."""

    def __init__(self, outcomes=None):
        self.calls: list[tuple[uuid.UUID, int]] = []
        self.outcomes = outcomes or {}

    async def __call__(self, reservation_id, fork_version, get_db_session, *, client, reader):
        self.calls.append((reservation_id, fork_version))
        outcome = self.outcomes.get(reservation_id, WIRING_PASS_APPLIED)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


async def _sweep(upstream, recorder, memory, clock, now=NOW, sessions=None):
    with patch.object(wiring_lag_sweep, "reconcile_lagging_wiring", new=recorder):
        return await run_wiring_lag_sweep(
            sessions or _Sessions(),
            client=upstream.client,
            memory=memory,
            now=now,
            monotonic=clock,
        )


# --- the sweep's choices --------------------------------------------------------------


async def test_a_lag_inside_the_window_is_left_to_the_consumer_and_reconciled_after_it():
    rid = uuid.uuid4()
    await _seed_states((rid, 1, False))
    upstream = _Upstream([_entry(rid, 2, NOW - timedelta(seconds=WINDOW))])
    recorder, memory, clock = _Recorder(), LagSweepMemory(), _Clock()
    stats = await _sweep(upstream, recorder, memory, clock)
    assert (stats["live"], stats["lagging"], recorder.calls) == (1, 0, [])
    stats = await _sweep(upstream, recorder, memory, clock, now=NOW + timedelta(seconds=1))
    assert (stats["lagging"], stats["reconciled"], recorder.calls) == (1, 1, [(rid, 2)])


async def test_applied_frozen_and_untimed_reservations_are_never_reconciled():
    applied, frozen, untimed, missing = (uuid.uuid4() for _ in range(4))
    await _seed_states((applied, 2, False), (frozen, 1, True), (untimed, 1, False))
    upstream = _Upstream(
        [_entry(applied), _entry(frozen), _entry(untimed, saved_at=None), _entry(missing)]
    )
    recorder = _Recorder()
    stats = await _sweep(upstream, recorder, LagSweepMemory(), _Clock())
    assert recorder.calls == [(missing, 2)], "only the reservation execution never applied"
    assert (stats["live"], stats["lagging"]) == (4, 1)


async def test_at_most_five_a_tick_oldest_first_then_the_least_recently_tried():
    rids = [uuid.uuid4() for _ in range(7)]
    await _seed_states(*((rid, 1, False) for rid in rids))
    # rids[0] was stored last, rids[6] first: the oldest lag goes first.
    forks = [_entry(rid, 2, OLD - timedelta(seconds=i)) for i, rid in enumerate(rids)]
    upstream = _Upstream(forks)
    failing = {rid: TransientUpstreamError("down") for rid in rids}
    recorder, memory, clock = _Recorder(failing), LagSweepMemory(), _Clock()
    await _sweep(upstream, recorder, memory, clock)
    assert [rid for rid, _v in recorder.calls] == rids[::-1][:LAG_RECONCILES_PER_TICK]
    recorder.calls.clear()
    clock.value += 60
    await _sweep(upstream, recorder, memory, clock)
    tried_second = [rid for rid, _v in recorder.calls]
    assert tried_second[:2] == [rids[1], rids[0]], "the two never tried go first"
    assert len(tried_second) == LAG_RECONCILES_PER_TICK


async def test_a_reservation_that_raises_never_stops_the_others_and_backs_off(caplog):
    bad, good = uuid.uuid4(), uuid.uuid4()
    await _seed_states((bad, 1, False), (good, 1, False))
    upstream = _Upstream([_entry(bad, 2, OLD - timedelta(seconds=5)), _entry(good)])
    recorder = _Recorder({bad: RuntimeError("boom secret text")})
    memory, clock = LagSweepMemory(), _Clock()
    with caplog.at_level(logging.DEBUG, logger="app.services.wiring_lag_sweep"):
        stats = await _sweep(upstream, recorder, memory, clock)
    assert recorder.calls == [(bad, 2), (good, 2)]
    assert (stats["failed"], stats["reconciled"]) == (1, 1)
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warning.action == "wiring_lag_reconcile_failed"
    assert (warning.reservation_id, warning.fork_version, warning.error_class) == (
        str(bad),
        2,
        "RuntimeError",
    )
    assert (warning.failures, warning.retry_in_seconds) == (1, 60.0)
    assert "boom" not in caplog.text, "no exception text reaches the log"
    async with TestSessionLocal() as s:
        (await s.get(ReservationWiringState, good)).last_applied_fork_version = 2
        await s.commit()

    # Inside its back-off it waits and costs nothing; after it, it is tried again and
    # the wait doubles; a new fork version starts it afresh.
    recorder.calls.clear()
    clock.value += 59
    stats = await _sweep(upstream, recorder, memory, clock)
    assert (recorder.calls, stats["waiting"]) == ([], 1)
    clock.value += 1
    await _sweep(upstream, recorder, memory, clock)
    assert recorder.calls == [(bad, 2)]
    assert memory.attempts[bad].not_before == clock.value + 120
    recorder.calls.clear()
    upstream.forks[0] = _entry(bad, 3, OLD)
    await _sweep(upstream, recorder, memory, clock)
    assert recorder.calls == [(bad, 3)]


async def test_a_permanent_failure_backs_off_up_to_one_hour_and_never_loops_hot():
    rid = uuid.uuid4()
    await _seed_states((rid, 1, False))
    upstream = _Upstream([_entry(rid)])
    recorder = _Recorder({rid: PermanentEventError("VLAN pool exhausted")})
    memory, clock = LagSweepMemory(), _Clock()
    waits = []
    for _ in range(9):
        await _sweep(upstream, recorder, memory, clock)
        waits.append(memory.attempts[rid].not_before - clock.value)
        clock.value = memory.attempts[rid].not_before
    assert waits == [60, 120, 240, 480, 960, 1920, 3600, 3600, 3600]
    assert len(recorder.calls) == 9


async def test_a_transient_failure_is_retried_at_the_next_tick_quietly(caplog):
    rid = uuid.uuid4()
    await _seed_states((rid, 1, False))
    upstream = _Upstream([_entry(rid)])
    recorder = _Recorder({rid: TransientUpstreamError("cabling 503")})
    memory, clock = LagSweepMemory(), _Clock()
    with caplog.at_level(logging.DEBUG, logger="app.services.wiring_lag_sweep"):
        for _ in range(3):
            stats = await _sweep(upstream, recorder, memory, clock)
            clock.value += 60
    assert len(recorder.calls) == 3
    assert stats["upstream_failed"] == 1
    assert [r for r in caplog.records if r.levelno > logging.DEBUG] == []
    recorder.outcomes.clear()
    stats = await _sweep(upstream, recorder, memory, clock)
    assert stats["reconciled"] == 1
    assert rid not in memory.attempts


async def test_a_listing_with_no_answer_does_nothing_quietly(caplog):
    rid = uuid.uuid4()
    await _seed_states((rid, 1, False))
    sessions = _Sessions()
    for upstream in (
        _Upstream([_entry(rid)], listing_status=503),
        _Upstream([_entry(rid)], listing_status=404),
        _Upstream([], listing_body={"forks": [{"reservation_id": "not-a-uuid"}]}),
        _Upstream([], listing_body={"forks": "nope"}),
        _Upstream([], listing_body={"forks": [_entry(rid) | {"latest_saved_at": "x"}]}),
    ):
        recorder = _Recorder()
        with caplog.at_level(logging.DEBUG, logger="app.services.wiring_lag_sweep"):
            stats = await _sweep(upstream, recorder, LagSweepMemory(), _Clock(), sessions=sessions)
        assert stats["listing_unavailable"] is True
        assert recorder.calls == []
    assert sessions.opened == 0, "no state read while cabling gives no answer"
    assert [r for r in caplog.records if r.levelno > logging.DEBUG] == []


async def test_a_stored_time_without_a_zone_is_read_as_utc():
    """A `latest_saved_at` with no offset is UTC (cabling sends one with an offset): it
    is compared with the sweep's aware clock instead of failing every tick."""
    rid = uuid.uuid4()
    await _seed_states((rid, 1, False))
    naive = OLD.replace(tzinfo=None).isoformat()
    upstream = _Upstream([_entry(rid) | {"latest_saved_at": naive}])
    recorder = _Recorder()
    stats = await _sweep(upstream, recorder, LagSweepMemory(), _Clock())
    assert (stats["lagging"], recorder.calls) == (1, [(rid, 2)])
    just_saved = (NOW - timedelta(seconds=1)).replace(tzinfo=None).isoformat()
    upstream = _Upstream([_entry(rid) | {"latest_saved_at": just_saved}])
    stats = await _sweep(upstream, _Recorder(), LagSweepMemory(), _Clock())
    assert stats["lagging"] == 0, "read as UTC, one second old"


@pytest.mark.parametrize(
    "entry",
    [
        "not-an-object",
        {"latest_fork_version": 2, "latest_saved_at": None},
        {"reservation_id": 7, "latest_fork_version": 2},
        {"reservation_id": "00000000-0000-0000-0000-000000000001", "latest_fork_version": "2"},
        {"reservation_id": "00000000-0000-0000-0000-000000000001", "latest_fork_version": True},
        {"reservation_id": "00000000-0000-0000-0000-000000000001"},
        {
            "reservation_id": "00000000-0000-0000-0000-000000000001",
            "latest_fork_version": 2,
            "latest_saved_at": 1765000000,
        },
    ],
    ids=[
        "entry-not-object",
        "no-id",
        "id-not-string",
        "version-string",
        "version-bool",
        "no-version",
        "time-not-string",
    ],
)
async def test_a_malformed_listing_entry_makes_the_listing_unusable(entry):
    upstream = _Upstream([], listing_body={"forks": [entry], "total": 1})
    recorder = _Recorder()
    stats = await _sweep(upstream, recorder, LagSweepMemory(), _Clock())
    assert (stats["listing_unavailable"], recorder.calls) == (True, [])


async def test_a_reservation_whose_pass_is_running_here_is_left_to_that_pass():
    rid = uuid.uuid4()
    await _seed_states((rid, 1, False))
    upstream, recorder = _Upstream([_entry(rid)]), _Recorder()
    async with nats_consumer._wiring_pass_lock(rid):
        stats = await _sweep(upstream, recorder, LagSweepMemory(), _Clock())
    assert (recorder.calls, stats["busy"]) == ([], 1)
    assert upstream.count("/internal/") == 1, "the listing only: no corroboration read"


async def test_a_reservation_whose_pass_slot_is_taken_elsewhere_is_left_and_not_counted_tried():
    """reconcile_lagging_wiring answers WIRING_PASS_BUSY (another pass holds the slot,
    on any replica): the sweep counts it busy, not attempted, and remembers no try."""
    rid = uuid.uuid4()
    await _seed_states((rid, 1, False))
    upstream, recorder = _Upstream([_entry(rid)]), _Recorder({rid: WIRING_PASS_BUSY})
    memory = LagSweepMemory()
    stats = await _sweep(upstream, recorder, memory, _Clock())
    assert (recorder.calls, stats["busy"], stats["attempted"]) == ([(rid, 2)], 1, 0)
    attempt = memory.attempts[rid]
    assert (attempt.failures, attempt.last_attempt, attempt.not_before) == (0, -math.inf, -math.inf)


async def test_a_pass_that_lost_its_pass_lock_is_counted_failed_and_backs_off():
    """WIRE-LAG-4 (issue #2115): a pass that finds its lock lost stops with
    WiringPassLockLost, which the sweep counts as a failure and backs off from."""
    rid = uuid.uuid4()
    await _seed_states((rid, 1, False))
    lost = nats_consumer.WiringPassLockLost("l2")
    upstream, recorder = _Upstream([_entry(rid)]), _Recorder({rid: lost})
    memory, clock = LagSweepMemory(), _Clock()
    stats = await _sweep(upstream, recorder, memory, clock)
    assert (stats["failed"], stats["attempted"], stats["reconciled"]) == (1, 1, 0)
    attempt = memory.attempts[rid]
    assert (attempt.failures, attempt.not_before) == (1, clock.value + 60)


@pytest.mark.parametrize(
    "outcome, stat, remembered",
    [
        (WIRING_PASS_STALE, "already_applied", False),
        (WIRING_PASS_UNVERIFIED, "unverified", True),
    ],
)
async def test_an_outcome_that_applied_nothing_logs_no_recovery(caplog, outcome, stat, remembered):
    rid = uuid.uuid4()
    await _seed_states((rid, 1, False))
    upstream, recorder = _Upstream([_entry(rid)]), _Recorder({rid: outcome})
    memory = LagSweepMemory()
    with caplog.at_level(logging.INFO, logger="app.services.wiring_lag_sweep"):
        stats = await _sweep(upstream, recorder, memory, _Clock())
    assert (stats[stat], stats["reconciled"]) == (1, 0)
    assert caplog.records == []
    assert (rid in memory.attempts) is remembered


async def test_an_unverified_reservation_backs_off_like_a_failure():
    """WIRE-LAG-3: a reservation reservations does not corroborate waits the same way a
    failing one does: the next tick inside the wait counts it waiting and sends no
    second status read; once the wait ends it is asked again and the wait doubles."""
    rid = uuid.uuid4()
    await _seed_states((rid, 1, False))
    upstream, recorder = _Upstream([_entry(rid)]), _Recorder({rid: WIRING_PASS_UNVERIFIED})
    memory, clock = LagSweepMemory(), _Clock()
    await _sweep(upstream, recorder, memory, clock)
    assert memory.attempts[rid].not_before == clock.value + 60
    clock.value += 59
    stats = await _sweep(upstream, recorder, memory, clock)
    assert (stats["waiting"], stats["attempted"], len(recorder.calls)) == (1, 0, 1)
    clock.value += 1
    await _sweep(upstream, recorder, memory, clock)
    assert len(recorder.calls) == 2
    assert memory.attempts[rid].not_before == clock.value + 120


async def test_a_reservation_no_longer_lagging_is_forgotten():
    """WIRE-LAG-3: the memory keeps only the reservations lagging at this tick."""
    failing, fixed = uuid.uuid4(), uuid.uuid4()
    await _seed_states((failing, 1, False), (fixed, 1, False))
    upstream = _Upstream([_entry(failing), _entry(fixed)])
    recorder = _Recorder({rid: RuntimeError("down") for rid in (failing, fixed)})
    memory, clock = LagSweepMemory(), _Clock()
    await _sweep(upstream, recorder, memory, clock)
    assert set(memory.attempts) == {failing, fixed}
    async with TestSessionLocal() as s:
        (await s.get(ReservationWiringState, fixed)).last_applied_fork_version = 2
        await s.commit()
    await _sweep(upstream, recorder, memory, clock)
    assert set(memory.attempts) == {failing}


async def test_one_info_line_per_recovered_reservation_with_ids_only(caplog):
    first, second = uuid.uuid4(), uuid.uuid4()
    await _seed_states((first, 1, False))
    upstream, recorder = _Upstream([_entry(first, 4), _entry(second, 2)]), _Recorder()
    with caplog.at_level(logging.INFO, logger="app.services.wiring_lag_sweep"):
        await _sweep(upstream, recorder, LagSweepMemory(), _Clock())
    lines = [r for r in caplog.records if r.levelno >= logging.INFO]
    assert [r.action for r in lines] == ["wiring_lag_reconciled"] * 2
    assert {(r.reservation_id, r.fork_version, r.last_applied) for r in lines} == {
        (str(first), 4, 1),
        (str(second), 2, None),
    }


# --- the entry point the sweep calls: the consumer's own gate and handler ---------------


async def test_the_sweeps_pass_is_the_consumers_gate_then_a_heal_pass_in_the_slot():
    rid = uuid.uuid4()
    upstream, sessions = _Upstream([]), _Sessions()
    seen = {}

    async def _pass(*args, slot):
        seen["args"] = args
        seen["slot_taken"] = nats_consumer.wiring_pass_running(rid)
        seen["slot_held"] = slot.held
        return WIRING_PASS_APPLIED

    with patch.object(nats_consumer, "_apply_wiring_changed", new=_pass):
        outcome = await nats_consumer.reconcile_lagging_wiring(
            rid, 7, sessions, client=upstream.client, reader="reader"
        )
    assert outcome == WIRING_PASS_APPLIED
    assert upstream.requests == [f"/internal/{rid}"]
    assert seen["args"] == (str(rid), 7, None, None, sessions, "reader"), "a heal: no delta"
    assert seen["slot_taken"] is True, "the pass runs inside the reservation's pass slot"
    assert seen["slot_held"] is True, "and is handed the slot it holds"
    assert not nats_consumer.wiring_pass_running(rid)


@pytest.mark.parametrize("status", ["CANCELLED", "COMPLETED", "PENDING_PROVISION"])
async def test_a_reservation_reservations_does_not_call_active_is_not_reconciled(status):
    handler = AsyncMock()
    with patch.object(nats_consumer, "_apply_wiring_changed", new=handler):
        outcome = await nats_consumer.reconcile_lagging_wiring(
            uuid.uuid4(), 2, _Sessions(), client=_Upstream([], status=status).client
        )
    assert outcome == WIRING_PASS_UNVERIFIED
    handler.assert_not_awaited()


@contextlib.asynccontextmanager
async def _refused(_get_db_session, _reservation_id, *, wait):
    assert wait is False, "the sweep never waits for the slot"
    yield nats_consumer.WiringPassSlot(False)


@pytest.mark.parametrize("held_where", ["this-process", "another-replica"])
async def test_a_taken_pass_slot_answers_busy_with_nothing_read(held_where):
    """The slot is tried before the corroboration read: taken in this process (the
    in-process lock) or on another replica (the advisory lock refused), the sweep's
    pass reads nothing and runs nothing."""
    rid = uuid.uuid4()
    upstream, handler = _Upstream([]), AsyncMock()
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(nats_consumer, "_apply_wiring_changed", new=handler))
        if held_where == "another-replica":
            stack.enter_context(patch.object(nats_consumer, "_replica_pass_lock", new=_refused))
            outcome = await nats_consumer.reconcile_lagging_wiring(
                rid, 2, _Sessions(), client=upstream.client
            )
        else:
            async with nats_consumer._wiring_pass_lock(rid):
                outcome = await asyncio.wait_for(
                    nats_consumer.reconcile_lagging_wiring(
                        rid, 2, _Sessions(), client=upstream.client
                    ),
                    5,
                )
    assert outcome == WIRING_PASS_BUSY
    assert upstream.requests == []
    handler.assert_not_awaited()


async def test_the_consumers_pass_waits_for_the_slot_and_runs_in_it():
    """handle_wiring_changed asks for the slot with wait=True and runs its pass inside."""
    rid = str(uuid.uuid4())
    order = []

    held = nats_consumer.WiringPassSlot(True)

    @contextlib.asynccontextmanager
    async def _slot(_get_db_session, reservation_id, *, wait):
        order.append(("enter", reservation_id, wait))
        yield held
        order.append(("exit", reservation_id))

    async def _pass(*args, slot):
        order.append(("pass", args[0], slot is held))
        return WIRING_PASS_APPLIED

    with (
        patch.object(nats_consumer, "wiring_pass_slot", new=_slot),
        patch.object(nats_consumer, "_apply_wiring_changed", new=_pass),
    ):
        outcome = await handle_wiring_changed({"reservation_id": rid, "fork_version": 3}, None)
    assert outcome == WIRING_PASS_APPLIED
    assert order == [("enter", rid, True), ("pass", rid, True), ("exit", rid)]


# --- functional: through the consumer, the dead letter, and the sweep ------------------

SW = str(uuid.uuid4())
SW_B = str(uuid.uuid4())
DUT1, DUT2, DUT3 = (str(uuid.uuid4()) for _ in range(3))
RES_ID = str(uuid.uuid4())
TEMPLATE = {"id": "tmpl-1", "name": "T", "sections": []}
SUCCESS = {"success": True, "output": {"result": True}, "error": None, "duration_ms": 1}


def _dev(device_id, ctype):
    return {
        "id": device_id,
        "name": ctype,
        "template_id": "tmpl-1",
        "driver_id": str(uuid.uuid5(uuid.NAMESPACE_OID, device_id)),
        "driver_sha256": "sha",
        "driver_filename": "driver.zip",
        "connection_type": ctype,
        "field_data": {"ip": "10.0.0.1"},
    }


DEVICES = {
    SW: _dev(SW, "Layer 1 Switch"),
    SW_B: _dev(SW_B, "Layer 1 Switch"),
    DUT1: _dev(DUT1, "Server"),
    DUT2: _dev(DUT2, "Server"),
    DUT3: _dev(DUT3, "Server"),
}


def _wire(device_a, port_a, device_b, port_b, edge_key):
    return {
        "device_a_id": device_a,
        "port_a": port_a,
        "device_b_id": device_b,
        "port_b": port_b,
        "layer": "L1",
        "physical_connection_id": None,
        "edge_key": edge_key,
    }


KEPT = [_wire(DUT1, "eth0", SW, "1/1", "e1"), _wire(SW, "1/2", DUT2, "eth0", "e1")]
REMOVED = [_wire(DUT1, "eth1", SW_B, "2/1", "e2"), _wire(SW_B, "2/2", DUT3, "eth0", "e2")]


class _FailsThenAnswers:
    """The fork read: raises TransientUpstreamError for the first `failures` reads,
    then answers `wires`."""

    def __init__(self, failures, wires):
        self.failures = failures
        self.wires = wires
        self.reads = 0

    def __call__(self, _reservation_id):
        self.reads += 1
        if self.reads <= self.failures:
            return TransientUpstreamError("fetch fork wiring: upstream 503")
        return self.wires


def _reader(fork_intents, protected_ports=None):
    return StubUpstreamReader(
        devices=lambda d: DEVICES.get(str(d)),
        templates=always(TEMPLATE),
        fork_intents=fork_intents,
        protected_ports=protected_ports or always(()),
    )


class _ProtectedPortsDown:
    """The protected-port read (WIRE-PROT-2's trigger): fails while `down`, then
    answers nothing protected. The stub asks this table once per device of a read."""

    def __init__(self):
        self.down = True

    def __call__(self, _device_id):
        if self.down:
            return ProtectedPortsUnavailable("list protected ports: upstream 404")
        return ()


def _driver_stack(calls):
    def _sandbox(driver_path, action, context, **kwargs):
        calls.append((context.get("HERD_device_id"), action))
        return SUCCESS

    stack = ExitStack()
    stack.enter_context(
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/d"))
    )
    stack.enter_context(
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=_sandbox)
    )
    return stack


def _msg(event, delivered):
    msg = MagicMock()
    msg.data = json.dumps(event).encode()
    msg.metadata.num_delivered = delivered
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()
    return msg


async def _l1_rows():
    async with TestSessionLocal() as s:
        rows = (await s.execute(select(L1ConnectionAssignment))).scalars().all()
    return sorted((str(r.switch_device_id), r.status) for r in rows)


@pytest.mark.parametrize("failing_read", ["fork", "protected_ports"])
async def test_a_dead_lettered_removal_is_applied_by_the_sweep_once_cabling_answers(
    caplog, failing_read
):
    sessions = _Sessions()
    calls: list[tuple[str, str]] = []
    with _driver_stack(calls):
        await handle_wiring_changed(
            {"reservation_id": RES_ID, "fork_version": 1},
            sessions,
            reader=_reader(always([*KEPT, *REMOVED])),
        )
    assert await _l1_rows() == sorted([(SW, "ACTIVE"), (SW_B, "ACTIVE")])

    # The save that removes e2: cabling stored version 2, and the failing read (the
    # fork, or the protected ports right after it) fails five times. The consumer
    # nacks deliveries 1 to 4 and dead-letters the 5th.
    if failing_read == "fork":
        fork = _FailsThenAnswers(5, KEPT)
        reader = _reader(fork)
    else:
        fork = _FailsThenAnswers(0, KEPT)
        protected = _ProtectedPortsDown()
        reader = _reader(fork, protected)
    event = {
        "event": "reservation.wiring_changed",
        "reservation_id": RES_ID,
        "fork_version": 2,
        "released": REMOVED,
        "built": [],
    }
    js = MagicMock(publish=AsyncMock())
    outcomes = []
    calls.clear()
    with (
        _driver_stack(calls),
        patch.object(nats_consumer, "_verify_reservation_event", new=AsyncMock(return_value=None)),
    ):
        for delivered in range(1, 6):
            outcomes.append(
                await process_reservation_message(
                    _msg(event, delivered),
                    js,
                    lambda data, factory, _key: handle_wiring_changed(data, factory, reader=reader),
                    sessions,
                )
            )
    assert outcomes == ["nak", "nak", "nak", "nak", "dlq"]
    js.publish.assert_awaited_once()
    assert calls == []
    assert await _l1_rows() == sorted([(SW, "ACTIVE"), (SW_B, "ACTIVE")]), "the link stays"
    if failing_read == "protected_ports":
        assert len(reader.reads_of("protected_ports")) == 5, "five failed reads"
        protected.down = False

    upstream = _Upstream([_entry(RES_ID, 2, OLD)])
    memory = LagSweepMemory()
    with (
        _driver_stack(calls),
        caplog.at_level(logging.INFO, logger="app.services.wiring_lag_sweep"),
    ):
        stats = await run_wiring_lag_sweep(
            sessions, client=upstream.client, reader=reader, memory=memory, now=NOW
        )
    assert stats["reconciled"] == 1
    assert [action for device, action in calls if action not in ("login", "logout")] == [
        "disconnect_ports"
    ]
    assert {device for device, action in calls if action == "disconnect_ports"} == {SW_B}
    assert await _l1_rows() == sorted([(SW, "ACTIVE"), (SW_B, "RELEASED")])
    async with TestSessionLocal() as s:
        state = await s.get(ReservationWiringState, uuid.UUID(RES_ID))
    assert state.last_applied_fork_version == 2
    assert [r.action for r in caplog.records if r.name == wiring_lag_sweep.__name__] == [
        "wiring_lag_reconciled"
    ]
    assert fork.reads == 6, "five reads by the consumer, then the sweep's one"

    # The next tick finds nothing owed and drives nothing.
    calls.clear()
    with _driver_stack(calls):
        stats = await run_wiring_lag_sweep(
            sessions, client=upstream.client, reader=reader, memory=memory, now=NOW
        )
    assert (stats["lagging"], calls) == (0, [])


async def test_the_sweep_does_nothing_while_cabling_still_fails_and_applies_at_the_first_answer():
    """The upstream keeps failing past the window: each tick's reconcile is deferred
    with nothing driven or stamped, and the first tick after it answers applies it."""
    sessions = _Sessions()
    calls: list[tuple[str, str]] = []
    with _driver_stack(calls):
        await handle_wiring_changed(
            {"reservation_id": RES_ID, "fork_version": 1},
            sessions,
            reader=_reader(always([*KEPT, *REMOVED])),
        )
    fork = _FailsThenAnswers(3, KEPT)
    reader = _reader(fork)
    upstream, memory = _Upstream([_entry(RES_ID, 2, OLD)]), LagSweepMemory()
    calls.clear()
    with _driver_stack(calls):
        for _ in range(3):
            stats = await run_wiring_lag_sweep(
                sessions, client=upstream.client, reader=reader, memory=memory, now=NOW
            )
            assert stats["upstream_failed"] == 1
        assert calls == []
        assert await _l1_rows() == sorted([(SW, "ACTIVE"), (SW_B, "ACTIVE")])
        stats = await run_wiring_lag_sweep(
            sessions, client=upstream.client, reader=reader, memory=memory, now=NOW
        )
    assert stats["reconciled"] == 1
    assert await _l1_rows() == sorted([(SW, "ACTIVE"), (SW_B, "RELEASED")])


# --- cost on many live reservations ------------------------------------------------------


async def test_many_live_reservations_with_no_lag_cost_one_listing_and_one_state_read_per_1000():
    rids = [uuid.uuid4() for _ in range(2500)]
    await _seed_states(*((rid, 3, False) for rid in rids))
    upstream = _Upstream([_entry(rid, 3) for rid in rids])
    sessions, recorder = _Sessions(), _Recorder()
    stats = await _sweep(upstream, recorder, LagSweepMemory(), _Clock(), sessions=sessions)
    assert (stats["live"], stats["lagging"]) == (2500, 0)
    assert upstream.requests == ["/internal/forks"] * 3
    assert sessions.opened == 3
    assert recorder.calls == []


async def test_the_walk_stops_at_the_total_when_it_is_a_multiple_of_the_page():
    """2,000 live forks are two full pages: the listing's total ends the walk, with no
    third request for an empty page."""
    rids = [uuid.uuid4() for _ in range(2000)]
    await _seed_states(*((rid, 3, False) for rid in rids))
    upstream = _Upstream([_entry(rid, 3) for rid in rids])
    stats = await _sweep(upstream, _Recorder(), LagSweepMemory(), _Clock())
    assert stats["live"] == 2000
    assert upstream.requests == ["/internal/forks"] * 2


@pytest.mark.parametrize("total", [2000, None], ids=["total-of-two-pages", "no-total"])
async def test_a_listing_that_repeats_its_first_page_is_no_answer(total):
    """Issue #2021: a cabling that ignores `skip` and answers its first page again used to
    end the walk by `total`, with the second page's lagging reservations never seen. The
    sweep now does nothing that tick, as for any listing it cannot use."""
    rids = [uuid.uuid4() for _ in range(1000)]
    await _seed_states(*((rid, 1, False) for rid in rids))
    body = {"forks": [_entry(rid, 3) for rid in rids]}
    if total is not None:
        body["total"] = total
    upstream, recorder, sessions = _Upstream([], listing_body=body), _Recorder(), _Sessions()
    stats = await _sweep(upstream, recorder, LagSweepMemory(), _Clock(), sessions=sessions)
    assert (stats["listing_unavailable"], recorder.calls) == (True, [])
    assert upstream.requests == ["/internal/forks"] * 2
    assert sessions.opened == 0


async def test_many_lagging_reservations_cost_at_most_five_reconciles_a_tick():
    rids = [uuid.uuid4() for _ in range(1500)]
    await _seed_states(*((rid, 2 if i % 10 else 1, False) for i, rid in enumerate(rids)))
    upstream = _Upstream([_entry(rid, 2) for rid in rids])
    sessions = _Sessions()
    handler = AsyncMock(return_value=WIRING_PASS_APPLIED)
    with patch.object(nats_consumer, "_apply_wiring_changed", new=handler):
        stats = await run_wiring_lag_sweep(
            sessions, client=upstream.client, memory=LagSweepMemory(), now=NOW, monotonic=_Clock()
        )
    assert (stats["lagging"], stats["reconciled"]) == (150, LAG_RECONCILES_PER_TICK)
    assert upstream.count("/internal/forks") == 2
    assert upstream.count("/internal/") - 2 == LAG_RECONCILES_PER_TICK, "one corroboration each"
    assert handler.await_count == LAG_RECONCILES_PER_TICK
    # Two state reads, plus one pass-slot session per reconcile.
    assert sessions.opened == 2 + LAG_RECONCILES_PER_TICK
