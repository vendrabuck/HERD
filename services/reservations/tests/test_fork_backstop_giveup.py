"""Fork backstop give-up counter (ADR 0009 phase 7 hardening, issue #448 item 1).

_backstop_missing_forks re-runs a 3-attempt retry backoff every sweep tick for any
ACTIVE topology-carrying reservation cabling has no fork for. Without a cap, a
reservation whose fork create fails PERMANENTLY (e.g. its parent topology was
deleted before any fork ever existed) would consume that backoff on every tick
forever. This suite pins: the cap is enforced, the give-up warning logs exactly
once, a successful create clears the counter, and unrelated reservations are not
cross-contaminated by another reservation's counter.
"""

import asyncio
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import Base, engine
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.services import reservation_service
from app.tasks import expiration
from app.tasks.expiration import _backstop_missing_forks
from sqlalchemy.ext.asyncio import async_sessionmaker

# _backstop_missing_forks opens its own AsyncSessionLocal against the app engine, so
# this suite must share that engine (mirrors test_fork_archive_reconcile.py).
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

USER_ID = uuid.uuid4()


@pytest.fixture(autouse=True)
def _clock():
    """Read the clock when each test starts, never at import (#1561)."""
    global NOW
    NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    # The attempt counter and the membership-refused set are both module-level,
    # in-memory, per-process state (issue #448 item 1's deliberate design, extended
    # by D3 of the 2026-09-04 fork endpoint-membership fix); reset them around every
    # test so tests do not leak state into each other.
    expiration._fork_backstop_attempts.clear()
    expiration._fork_backstop_last_asked.clear()
    reservation_service._fork_membership_refused.clear()
    yield
    expiration._fork_backstop_attempts.clear()
    expiration._fork_backstop_last_asked.clear()
    reservation_service._fork_membership_refused.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _insert_active(topology_id: uuid.UUID | None = None) -> uuid.UUID:
    res = Reservation(
        user_id=USER_ID,
        owner_name="owner",
        device_ids=[str(uuid.uuid4())],
        topology_id=topology_id or uuid.uuid4(),
        topology_type=TopologyType.PHYSICAL,
        purpose="t",
        start_time=NOW - timedelta(hours=1),
        end_time=NOW + timedelta(hours=2),
        status=ReservationStatus.ACTIVE,
    )
    async with TestSessionLocal() as db:
        db.add(res)
        await db.commit()
        await db.refresh(res)
        return res.id


@pytest.mark.asyncio
async def test_backs_off_after_cap():
    """A permanently failing create is attempted up to the cap, then skipped."""
    rid = await _insert_active()
    create = AsyncMock(return_value=False)
    with patch.object(expiration, "_create_reservation_fork_best_effort", create):
        for _ in range(expiration._FORK_BACKSTOP_MAX_ATTEMPTS):
            await _backstop_missing_forks(known_fork_ids=set())
        assert create.await_count == expiration._FORK_BACKSTOP_MAX_ATTEMPTS

        # One more tick past the cap: no further create call.
        await _backstop_missing_forks(known_fork_ids=set())
        assert create.await_count == expiration._FORK_BACKSTOP_MAX_ATTEMPTS

    assert expiration._fork_backstop_attempts[rid] == expiration._FORK_BACKSTOP_MAX_ATTEMPTS


@pytest.mark.asyncio
async def test_give_up_logs_once(caplog):
    """The give-up warning fires exactly once, at the tick that hits the cap."""
    await _insert_active()
    create = AsyncMock(return_value=False)
    with (
        patch.object(expiration, "_create_reservation_fork_best_effort", create),
        caplog.at_level(logging.WARNING, logger="app.tasks.expiration"),
    ):
        for _ in range(expiration._FORK_BACKSTOP_MAX_ATTEMPTS + 2):
            await _backstop_missing_forks(known_fork_ids=set())

    give_up_records = [
        r for r in caplog.records if getattr(r, "action", None) == "fork_backstop_give_up"
    ]
    assert len(give_up_records) == 1


@pytest.mark.asyncio
async def test_successful_create_clears_counter():
    """A create that eventually succeeds resets the counter to zero."""
    rid = await _insert_active()
    create = AsyncMock(side_effect=[False, False, True])
    with patch.object(expiration, "_create_reservation_fork_best_effort", create):
        await _backstop_missing_forks(known_fork_ids=set())
        await _backstop_missing_forks(known_fork_ids=set())
        assert expiration._fork_backstop_attempts[rid] == 2

        await _backstop_missing_forks(known_fork_ids=set())
        assert create.await_count == 3

    # The successful create cleared the counter entirely (no stale entry left behind).
    assert rid not in expiration._fork_backstop_attempts


@pytest.mark.asyncio
async def test_fork_appearing_via_known_ids_clears_counter():
    """A fork that shows up through another path (known_fork_ids) also clears state."""
    rid = await _insert_active()
    create = AsyncMock(return_value=False)
    with patch.object(expiration, "_create_reservation_fork_best_effort", create):
        await _backstop_missing_forks(known_fork_ids=set())
        await _backstop_missing_forks(known_fork_ids=set())
        assert expiration._fork_backstop_attempts[rid] == 2

        # The fork now exists (e.g. the owner lazily created it): the sweep must not
        # call create again and must clear the stale counter.
        await _backstop_missing_forks(known_fork_ids={rid})

    assert create.await_count == 2
    assert rid not in expiration._fork_backstop_attempts


@pytest.mark.asyncio
async def test_different_reservation_unaffected():
    """One reservation giving up does not throttle or affect another's attempts."""
    stuck = await _insert_active()
    healthy = await _insert_active()

    async def fake_create(
        reservation_id, topology_id, created_by=None, member_device_ids=None, **_
    ):
        return reservation_id == healthy

    create = AsyncMock(side_effect=fake_create)
    with patch.object(expiration, "_create_reservation_fork_best_effort", create):
        for _ in range(expiration._FORK_BACKSTOP_MAX_ATTEMPTS + 2):
            await _backstop_missing_forks(known_fork_ids=set())

    # The stuck reservation gave up at the cap and is no longer called.
    assert expiration._fork_backstop_attempts[stuck] == expiration._FORK_BACKSTOP_MAX_ATTEMPTS
    # The healthy reservation succeeded every time and was never throttled or counted.
    assert healthy not in expiration._fork_backstop_attempts

    stuck_calls = sum(1 for c in create.await_args_list if c.args[0] == stuck)
    healthy_calls = sum(1 for c in create.await_args_list if c.args[0] == healthy)
    assert stuck_calls == expiration._FORK_BACKSTOP_MAX_ATTEMPTS
    assert healthy_calls == expiration._FORK_BACKSTOP_MAX_ATTEMPTS + 2


@pytest.mark.asyncio
async def test_stale_counter_pruned_when_reservation_leaves_active():
    """A reservation that accrues a nonzero counter and then leaves the ACTIVE-with-
    topology row set entirely (e.g. the user cancels it before the fork ever succeeds,
    the exact target scenario: parent topology deleted, reservation never fixed) must
    not leak its counter forever. Neither existing pop site fires for a reservation
    that is no longer visited at all, so the top-of-function prune is what clears it.
    A sibling reservation that also has a nonzero counter but stays ACTIVE must keep
    its counter across that same prune: pruning is scoped to the departed key, not a
    blanket clear.
    """
    departs = await _insert_active()
    stays = await _insert_active()

    # Both fail every create; both accrue a counter of 2.
    create = AsyncMock(return_value=False)
    with patch.object(expiration, "_create_reservation_fork_best_effort", create):
        await _backstop_missing_forks(known_fork_ids=set())
        await _backstop_missing_forks(known_fork_ids=set())

    assert expiration._fork_backstop_attempts[departs] == 2
    assert expiration._fork_backstop_attempts[stays] == 2

    # `departs` ends (cancelled) before its fork ever succeeded: it drops out of the
    # ACTIVE-with-topology query entirely, so it is never visited by the per-row loop
    # again.
    async with TestSessionLocal() as db:
        res = await db.get(Reservation, departs)
        res.status = ReservationStatus.CANCELLED
        await db.commit()

    with patch.object(expiration, "_create_reservation_fork_best_effort", create):
        await _backstop_missing_forks(known_fork_ids=set())

    assert departs not in expiration._fork_backstop_attempts
    # `stays` is still ACTIVE and still forkless, so it is visited, fails again, and
    # its counter is untouched by the prune (it only advances from the normal path).
    assert expiration._fork_backstop_attempts[stays] == 3


# --- Endpoint-membership refusal is never retried (D3, 2026-09-04 sweep finding) ---


@pytest.mark.asyncio
async def test_membership_refused_reservation_is_never_retried():
    """Once a reservation's fork create is marked membership-refused, the backstop
    skips it on every later tick with no create call at all: unlike a transient
    failure, a 409 refusal will not resolve itself on a retry, so it bypasses the
    bounded give-up counter entirely rather than spending attempts on it."""
    rid = await _insert_active()
    reservation_service._fork_membership_refused.add(rid)
    create = AsyncMock(return_value=False)
    with patch.object(expiration, "_create_reservation_fork_best_effort", create):
        for _ in range(3):
            await _backstop_missing_forks(known_fork_ids=set())
    create.assert_not_awaited()
    assert rid not in expiration._fork_backstop_attempts


@pytest.mark.asyncio
async def test_membership_refusal_pruned_when_reservation_leaves_active():
    """The refusal marker is pruned the same way the attempts counter is: a
    reservation that ends before the conflict is resolved does not leak its
    marker for the life of the process."""
    rid = await _insert_active()
    reservation_service._fork_membership_refused.add(rid)

    async with TestSessionLocal() as db:
        res = await db.get(Reservation, rid)
        res.status = ReservationStatus.CANCELLED
        await db.commit()

    create = AsyncMock(return_value=False)
    with patch.object(expiration, "_create_reservation_fork_best_effort", create):
        await _backstop_missing_forks(known_fork_ids=set())

    assert rid not in reservation_service._fork_membership_refused


# --- The cost of one tick is bounded (RES-FORK-14) -----------------------------------


def _port_claim() -> reservation_service.ForkMembershipRefused:
    """What `_create_reservation_fork` raises for cabling's port-claim 409."""
    detail = {"conflicts": [{"device_id": str(uuid.uuid4()), "port": "p9"}]}
    return reservation_service._fork_create_refused(httpx.Response(409, json={"detail": detail}))


def test_the_backstop_bound_is_five_one_try_creates_of_ten_seconds():
    assert expiration._FORK_BACKSTOP_BATCH == 5
    assert expiration._FORK_BACKSTOP_CREATE_DEADLINE_SECONDS == 10.0


async def test_a_tick_asks_at_most_the_batch_once_each_and_every_row_in_turn():
    """Twelve rows and a cabling that fails every create: each tick makes exactly
    _FORK_BACKSTOP_BATCH calls, one per row with no retry and no backoff, and the
    rotation asks every row within ceil(12 / 5) = 3 ticks, least recently asked first."""
    rows = sorted([await _insert_active() for _ in range(12)])
    create = AsyncMock(side_effect=RuntimeError("cabling down"))
    sleep = AsyncMock()
    batch = expiration._FORK_BACKSTOP_BATCH
    asked_per_tick: list[list[uuid.UUID]] = []
    with (
        patch.object(reservation_service, "_create_reservation_fork", create),
        patch.object(asyncio, "sleep", sleep),
    ):
        for _ in range(3):
            before = create.await_count
            await _backstop_missing_forks(known_fork_ids=set())
            asked_per_tick.append([c.args[0] for c in create.await_args_list[before:]])

    sleep.assert_not_awaited()
    assert [len(tick) for tick in asked_per_tick] == [batch, batch, batch]
    assert all(len(set(tick)) == len(tick) for tick in asked_per_tick)
    assert asked_per_tick[0] == rows[:5]
    assert asked_per_tick[1] == rows[5:10]
    # The two never asked go first, then the three asked longest ago.
    assert asked_per_tick[2] == rows[10:] + rows[:3]
    assert {rid for tick in asked_per_tick for rid in tick} == set(rows)
    assert expiration._fork_backstop_attempts == {
        rid: (2 if rid in rows[:3] else 1) for rid in rows
    }


async def test_rows_cabling_keeps_refusing_never_starve_a_new_row():
    """A full batch of port-claimed rows that cabling refuses every tick is asked again
    and again, yet a row that starts waiting later is asked on the very next tick."""
    refused = [await _insert_active() for _ in range(expiration._FORK_BACKSTOP_BATCH)]
    newcomer_ids: list[uuid.UUID] = []

    async def create(reservation_id, *args, **kwargs):
        if reservation_id in refused:
            raise _port_claim()
        return 1

    with patch.object(reservation_service, "_create_reservation_fork", create):
        await _backstop_missing_forks(known_fork_ids=set())
        assert set(expiration._fork_backstop_last_asked) == set(refused)
        newcomer_ids.append(await _insert_active())
        asked = AsyncMock(wraps=create)
        with patch.object(reservation_service, "_create_reservation_fork", asked):
            await _backstop_missing_forks(known_fork_ids=set())

    first_asked = asked.await_args_list[0].args[0]
    assert first_asked == newcomer_ids[0]
    assert asked.await_count == expiration._FORK_BACKSTOP_BATCH


@pytest.mark.timeout(60)
async def test_a_hung_cabling_holds_a_tick_for_at_most_the_batch_times_the_deadline(caplog):
    """A cabling that never answers: every create is cancelled at the deadline, the
    tick asks only the batch, and it ends within batch * deadline plus one second of
    scheduling slack (2.25 s), under the 3 s that one wait per row would take."""
    for _ in range(12):
        await _insert_active()
    cancelled = 0

    async def hang(*args, **kwargs):
        nonlocal cancelled
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled += 1
            raise

    deadline = 0.25
    with (
        patch.object(reservation_service, "_create_reservation_fork", hang),
        patch.object(expiration, "_FORK_BACKSTOP_CREATE_DEADLINE_SECONDS", deadline),
        caplog.at_level(logging.ERROR, logger="app.services.reservation_service"),
    ):
        started = time.monotonic()
        await _backstop_missing_forks(known_fork_ids=set())
        elapsed = time.monotonic() - started

    batch = expiration._FORK_BACKSTOP_BATCH
    assert cancelled == batch
    assert elapsed < batch * deadline + 1.0
    failed = [
        r for r in caplog.records if getattr(r, "action", None) == "reservation_fork_create_failed"
    ]
    assert len(failed) == batch
    assert sorted(expiration._fork_backstop_attempts.values()) == [1] * batch
