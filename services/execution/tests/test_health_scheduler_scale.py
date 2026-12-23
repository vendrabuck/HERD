"""Unit tests for the fleet-scale health polling additions (issue #24).

Covers the four workstreams: batch size and bounded concurrency (run_tick's
claim LIMIT and semaphore), event-driven tier transitions (persisted
poll_tier plus interval override resolution), the poller-only run mode
(router mounting), and the per-tick structured log. Same in-memory sqlite
shape as test_health_scheduler.py; fire_poll is stubbed with event-gated
fakes so concurrency invariants are asserted deterministically, never with
wall-clock sleeps.
"""

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.models.device_health_status import DeviceHealthStatus
from app.services import health_scheduler
from app.services.device_absence import DevicesAnswer
from app.services.health_scheduler import (
    TIER_IDLE,
    TIER_IN_USE,
    _effective_interval,
    apply_reservation_event_tiers,
    apply_tier_transition,
    run_tick,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

# File-backed sqlite, unlike the :memory: engine the sibling suites use: the
# concurrency tests here run genuinely overlapping sessions, and aiosqlite
# :memory: shares one connection (StaticPool) across sessions, which cannot
# host two interleaved transactions. A file gives each session its own
# connection, matching the concurrent-poller shape under test. The file lives in
# a directory pytest owns, made by `_file_backed_engine` when this module's first
# test starts (not at import, which would leave a file in the system temp root
# whenever the module is collected and none of its tests run).
engine = None
TestSessionLocal = None


@asynccontextmanager
async def _noop_db_session():
    yield AsyncMock()


def _noop_get_db_session():
    """Protocol-correct get_db_session stand-in yielding a mock session.

    The terminal-event wiring-state freeze (ADR 0007 Decision 7, issue #345)
    opens a session on reservation.completed/cancelled/failed; a bare AsyncMock
    passed as get_db_session is not an async context manager, so it must be a
    real (mock-backed) one to avoid leaking an un-awaited coroutine. The function
    identity is stable, so dispatch-argument assertions still match.
    """
    return _noop_db_session()


@pytest.fixture(scope="module", autouse=True)
def _file_backed_engine(tmp_path_factory):
    global engine, TestSessionLocal
    db_path = tmp_path_factory.mktemp("herd_health_scale") / "health_scale.sqlite"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", echo=False)
    TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    health_scheduler._registry.clear()
    # Mark the registry fresh so run_tick never tries a real inventory fetch.
    health_scheduler._registry_last_refresh = datetime.now(timezone.utc)
    health_scheduler._template_cache.clear()
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    health_scheduler._registry.clear()
    health_scheduler._registry_last_refresh = None
    health_scheduler._template_cache.clear()


async def _seed_row(
    *,
    next_poll_at: datetime,
    poll_tier: str = TIER_IDLE,
    registry_interval: int | None = 60,
) -> uuid.UUID:
    device_id = uuid.uuid4()
    async with TestSessionLocal() as db:
        db.add(
            DeviceHealthStatus(
                device_id=device_id,
                next_poll_at=next_poll_at,
                poll_tier=poll_tier,
            )
        )
        await db.commit()
    if registry_interval is not None:
        health_scheduler._registry[device_id] = registry_interval
    return device_id


def _as_utc(dt: datetime) -> datetime:
    # SQLite drops tzinfo on read; tag UTC for comparisons.
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


async def _get_row(device_id: uuid.UUID) -> DeviceHealthStatus:
    async with TestSessionLocal() as db:
        return await db.get(DeviceHealthStatus, device_id)


# --- Config defaults pin the "preserve current behavior" contract ---


def test_fleet_scale_defaults_match_pre_24_behavior():
    """batch 10 (the old hardcoded LIMIT), concurrency 1 (the old sequential
    firing), tier overrides off, full API mounted."""
    from app.config import Settings

    fields = Settings.model_fields
    assert fields["health_poll_batch_size"].default == 10
    assert fields["health_poll_max_concurrency"].default == 1
    assert fields["health_poll_in_use_interval_seconds"].default == 0
    assert fields["health_poll_idle_interval_seconds"].default == 0
    assert fields["execution_poller_only"].default is False


# --- Batch size ---


@pytest.mark.asyncio
async def test_run_tick_claims_at_most_batch_size(monkeypatch):
    monkeypatch.setattr(health_scheduler.settings, "health_poll_batch_size", 3)
    now = datetime.now(timezone.utc)
    for _ in range(5):
        await _seed_row(next_poll_at=now - timedelta(seconds=10))

    fired: list[uuid.UUID] = []

    async def stub(session_factory, device_id, interval, nc=None):
        fired.append(device_id)

    monkeypatch.setattr(health_scheduler, "fire_poll", stub)
    stats = await run_tick(TestSessionLocal, client=None)

    # rows_due reports the full backlog; only the batch is claimed and fired.
    assert stats["rows_due"] == 5
    assert stats["rows_claimed"] == 3
    assert stats["polls_fired"] == 3
    assert len(fired) == 3


# --- Bounded concurrency ---


@pytest.mark.asyncio
async def test_run_tick_bounds_concurrency_to_k(monkeypatch):
    """With N=5 due and k=2, at most 2 polls are in flight at once; the other
    3 report as deferred and still all fire. The stub holds the first two
    polls open behind an Event, so the max-in-flight invariant is observed at
    a deterministic point rather than inferred from timing."""
    monkeypatch.setattr(health_scheduler.settings, "health_poll_max_concurrency", 2)
    monkeypatch.setattr(health_scheduler.settings, "health_poll_batch_size", 10)
    now = datetime.now(timezone.utc)
    for _ in range(5):
        await _seed_row(next_poll_at=now - timedelta(seconds=10))

    in_flight = 0
    max_in_flight = 0
    fired: list[uuid.UUID] = []
    release = asyncio.Event()
    two_running = asyncio.Event()

    async def stub(session_factory, device_id, interval, nc=None):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        fired.append(device_id)
        if in_flight == 2:
            two_running.set()
        await release.wait()
        in_flight -= 1

    monkeypatch.setattr(health_scheduler, "fire_poll", stub)
    tick = asyncio.create_task(run_tick(TestSessionLocal, client=None))

    await asyncio.wait_for(two_running.wait(), timeout=5)
    # Two polls hold the semaphore open right now; nothing else got in.
    assert in_flight == 2
    release.set()
    stats = await asyncio.wait_for(tick, timeout=5)

    assert max_in_flight == 2
    assert len(fired) == 5
    assert stats["polls_fired"] == 5
    assert stats["polls_deferred"] == 3


@pytest.mark.asyncio
async def test_run_tick_default_concurrency_is_sequential(monkeypatch):
    """k=1 (the default): polls never overlap, matching pre-#24 behavior."""
    now = datetime.now(timezone.utc)
    for _ in range(3):
        await _seed_row(next_poll_at=now - timedelta(seconds=10))

    in_flight = 0
    max_in_flight = 0

    async def stub(session_factory, device_id, interval, nc=None):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0)
        in_flight -= 1

    monkeypatch.setattr(health_scheduler, "fire_poll", stub)
    stats = await run_tick(TestSessionLocal, client=None)

    assert max_in_flight == 1
    assert stats["polls_fired"] == 3


# --- Claim arbitration across ticks and instances ---


@pytest.mark.asyncio
async def test_sequential_ticks_do_not_double_poll(monkeypatch):
    """A claimed row is pushed past `now`, so a second tick finds nothing."""
    now = datetime.now(timezone.utc)
    device_id = await _seed_row(next_poll_at=now - timedelta(seconds=10))

    fired: list[uuid.UUID] = []

    async def stub(session_factory, did, interval, nc=None):
        fired.append(did)

    monkeypatch.setattr(health_scheduler, "fire_poll", stub)
    first = await run_tick(TestSessionLocal, client=None)
    second = await run_tick(TestSessionLocal, client=None)

    assert fired == [device_id]
    assert first["polls_fired"] == 1
    assert second["rows_due"] == 0
    assert second["polls_fired"] == 0


@pytest.mark.asyncio
async def test_concurrent_ticks_claim_each_row_exactly_once(monkeypatch):
    """Two poller instances against one schema: the conditional-update claim
    arbitrates, so every device fires exactly once across both ticks.

    Scope note: SQLite ignores FOR UPDATE SKIP LOCKED, so this pins the
    conditional-UPDATE guard (the correctness guarantee) only; the SKIP
    LOCKED fast path is exercised on the live Postgres stack.

    A two-party barrier on _due_rows holds each tick until BOTH have read the
    full due list, so both ticks try to claim all three rows and only the
    claim's `next_poll_at <= now` guard can keep a row from firing twice."""
    now = datetime.now(timezone.utc)
    ids = {await _seed_row(next_poll_at=now - timedelta(seconds=10)) for _ in range(3)}

    fired: list[uuid.UUID] = []

    async def stub(session_factory, did, interval, nc=None):
        fired.append(did)
        await asyncio.sleep(0)

    monkeypatch.setattr(health_scheduler, "fire_poll", stub)

    both_read = asyncio.Barrier(2)
    real_due_rows = health_scheduler._due_rows

    async def _due_rows_then_wait(db, now, device_ids, limit):
        rows = await real_due_rows(db, now, device_ids, limit)
        if device_ids:
            assert len(rows) == 3
            await asyncio.wait_for(both_read.wait(), timeout=5)
        return rows

    monkeypatch.setattr(health_scheduler, "_due_rows", _due_rows_then_wait)
    stats_a, stats_b = await asyncio.gather(
        run_tick(TestSessionLocal, client=None),
        run_tick(TestSessionLocal, client=None),
    )

    assert stats_a["rows_due"] == 3 and stats_b["rows_due"] == 3, "both ticks saw every row"
    assert sorted(str(d) for d in fired) == sorted(str(d) for d in ids)
    assert stats_a["polls_fired"] + stats_b["polls_fired"] == 3
    assert stats_a["rows_claimed"] + stats_b["rows_claimed"] == 3


@pytest.mark.asyncio
async def test_run_tick_skips_device_dropped_from_registry(monkeypatch):
    now = datetime.now(timezone.utc)
    device_id = await _seed_row(next_poll_at=now - timedelta(seconds=10), registry_interval=None)

    stub = AsyncMock()
    monkeypatch.setattr(health_scheduler, "fire_poll", stub)
    # The device exists and has no interval: the removal is test_health_row_removal.py's,
    # the interval test_health_first_poll.py's.
    asked = []

    async def _no_interval(device_ids):
        asked.append(list(device_ids))
        return DevicesAnswer(intervals={device_id: None})

    monkeypatch.setattr(health_scheduler, "ask_inventory_about", _no_interval)
    stats = await run_tick(TestSessionLocal, client=None)

    stub.assert_not_awaited()
    assert asked == [[device_id]]
    assert stats["polls_fired"] == 0
    row = await _get_row(device_id)
    # Pushed out by roughly the registry refresh interval so it does not
    # reappear every tick.
    assert _as_utc(row.next_poll_at) > now + timedelta(seconds=100)


# --- Tier interval resolution ---


def test_effective_interval_defaults_resolve_registry_interval(monkeypatch):
    """Both overrides at 0 (default): every tier resolves exactly the
    registry interval, the pre-#24 cadence."""
    monkeypatch.setattr(health_scheduler.settings, "health_poll_in_use_interval_seconds", 0)
    monkeypatch.setattr(health_scheduler.settings, "health_poll_idle_interval_seconds", 0)
    assert _effective_interval(60, TIER_IDLE) == 60
    assert _effective_interval(60, TIER_IN_USE) == 60
    assert _effective_interval(60, None) == 60


def test_effective_interval_per_tier_overrides(monkeypatch):
    monkeypatch.setattr(health_scheduler.settings, "health_poll_in_use_interval_seconds", 15)
    monkeypatch.setattr(health_scheduler.settings, "health_poll_idle_interval_seconds", 600)
    assert _effective_interval(60, TIER_IN_USE) == 15
    assert _effective_interval(60, TIER_IDLE) == 600
    # Unknown/NULL tier behaves as idle, matching the column default.
    assert _effective_interval(60, None) == 600


def test_effective_interval_single_override(monkeypatch):
    monkeypatch.setattr(health_scheduler.settings, "health_poll_in_use_interval_seconds", 15)
    monkeypatch.setattr(health_scheduler.settings, "health_poll_idle_interval_seconds", 0)
    assert _effective_interval(60, TIER_IN_USE) == 15
    assert _effective_interval(60, TIER_IDLE) == 60


@pytest.mark.asyncio
async def test_run_tick_fires_with_tier_resolved_interval(monkeypatch):
    """An in-use device polls on the in-use cadence, not the registry one."""
    monkeypatch.setattr(health_scheduler.settings, "health_poll_in_use_interval_seconds", 10)
    now = datetime.now(timezone.utc)
    in_use_id = await _seed_row(
        next_poll_at=now - timedelta(seconds=10), poll_tier=TIER_IN_USE, registry_interval=60
    )
    idle_id = await _seed_row(
        next_poll_at=now - timedelta(seconds=10), poll_tier=TIER_IDLE, registry_interval=60
    )

    intervals: dict[uuid.UUID, int] = {}

    async def stub(session_factory, device_id, interval, nc=None):
        intervals[device_id] = interval

    monkeypatch.setattr(health_scheduler, "fire_poll", stub)
    await run_tick(TestSessionLocal, client=None)

    assert intervals[in_use_id] == 10
    assert intervals[idle_id] == 60


# --- Tier transitions ---


@pytest.mark.asyncio
async def test_in_use_transition_shortens_next_poll(monkeypatch):
    monkeypatch.setattr(health_scheduler.settings, "health_poll_in_use_interval_seconds", 60)
    now = datetime.now(timezone.utc)
    device_id = await _seed_row(next_poll_at=now + timedelta(hours=1))

    await apply_tier_transition(TestSessionLocal, [str(device_id)], TIER_IN_USE)

    row = await _get_row(device_id)
    assert row.poll_tier == TIER_IN_USE
    nxt = _as_utc(row.next_poll_at)
    assert nxt <= now + timedelta(seconds=61)
    assert nxt > now


@pytest.mark.asyncio
async def test_in_use_transition_never_delays_a_due_row(monkeypatch):
    """Pulling earlier only: a row already due stays due."""
    monkeypatch.setattr(health_scheduler.settings, "health_poll_in_use_interval_seconds", 60)
    now = datetime.now(timezone.utc)
    device_id = await _seed_row(next_poll_at=now - timedelta(seconds=30))

    await apply_tier_transition(TestSessionLocal, [str(device_id)], TIER_IN_USE)

    row = await _get_row(device_id)
    assert row.poll_tier == TIER_IN_USE
    assert _as_utc(row.next_poll_at) <= now


@pytest.mark.asyncio
async def test_in_use_transition_with_default_config_leaves_schedule(monkeypatch):
    """Override at 0 (default): the tier flips but the schedule is untouched,
    so default config preserves the pre-#24 cadence exactly."""
    monkeypatch.setattr(health_scheduler.settings, "health_poll_in_use_interval_seconds", 0)
    now = datetime.now(timezone.utc)
    scheduled = now + timedelta(hours=1)
    device_id = await _seed_row(next_poll_at=scheduled)

    await apply_tier_transition(TestSessionLocal, [str(device_id)], TIER_IN_USE)

    row = await _get_row(device_id)
    assert row.poll_tier == TIER_IN_USE
    assert abs((_as_utc(row.next_poll_at) - scheduled).total_seconds()) < 1


@pytest.mark.asyncio
async def test_idle_transition_sets_tier_only(monkeypatch):
    monkeypatch.setattr(health_scheduler.settings, "health_poll_idle_interval_seconds", 600)
    now = datetime.now(timezone.utc)
    scheduled = now + timedelta(seconds=30)
    device_id = await _seed_row(next_poll_at=scheduled, poll_tier=TIER_IN_USE)

    await apply_tier_transition(TestSessionLocal, [str(device_id)], TIER_IDLE)

    row = await _get_row(device_id)
    assert row.poll_tier == TIER_IDLE
    # next_poll_at untouched; the idle cadence applies from the next poll.
    assert abs((_as_utc(row.next_poll_at) - scheduled).total_seconds()) < 1


@pytest.mark.asyncio
async def test_in_use_transition_inserts_missing_row():
    """A device reserved before its first registry seed still gets the in-use
    tier (and an immediately-due row) instead of idling all reservation."""
    device_id = uuid.uuid4()

    await apply_tier_transition(TestSessionLocal, [str(device_id)], TIER_IN_USE)

    row = await _get_row(device_id)
    assert row is not None
    assert row.poll_tier == TIER_IN_USE


@pytest.mark.asyncio
async def test_tier_survives_restart_via_persistence():
    """The tier is a column, not process state: a fresh session (standing in
    for a restarted service) reads the same tier back."""
    now = datetime.now(timezone.utc)
    device_id = await _seed_row(next_poll_at=now + timedelta(minutes=5))
    await apply_tier_transition(TestSessionLocal, [str(device_id)], TIER_IN_USE)

    fresh_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with fresh_factory() as db:
        row = await db.get(DeviceHealthStatus, device_id)
        assert row.poll_tier == TIER_IN_USE


# --- Event mapping ---


@pytest.mark.asyncio
async def test_reservation_created_moves_devices_in_use():
    now = datetime.now(timezone.utc)
    device_id = await _seed_row(next_poll_at=now + timedelta(minutes=5))
    event = {"reservation_id": str(uuid.uuid4()), "device_ids": [str(device_id)]}

    await apply_reservation_event_tiers(TestSessionLocal, "reservation.created", event)

    assert (await _get_row(device_id)).poll_tier == TIER_IN_USE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event_type",
    ["reservation.completed", "reservation.cancelled", "reservation.failed"],
)
async def test_terminal_events_move_devices_idle(event_type):
    now = datetime.now(timezone.utc)
    device_id = await _seed_row(next_poll_at=now + timedelta(minutes=5), poll_tier=TIER_IN_USE)
    event = {"reservation_id": str(uuid.uuid4()), "device_ids": [str(device_id)]}

    await apply_reservation_event_tiers(TestSessionLocal, event_type, event)

    assert (await _get_row(device_id)).poll_tier == TIER_IDLE


@pytest.mark.asyncio
async def test_reservation_updated_splits_kept_and_removed():
    now = datetime.now(timezone.utc)
    kept = await _seed_row(next_poll_at=now + timedelta(minutes=5))
    removed = await _seed_row(next_poll_at=now + timedelta(minutes=5), poll_tier=TIER_IN_USE)
    event = {
        "reservation_id": str(uuid.uuid4()),
        "device_ids": [str(kept)],
        "removed_device_ids": [str(removed)],
    }

    await apply_reservation_event_tiers(TestSessionLocal, "reservation.updated", event)

    assert (await _get_row(kept)).poll_tier == TIER_IN_USE
    assert (await _get_row(removed)).poll_tier == TIER_IDLE


@pytest.mark.asyncio
async def test_unrelated_event_changes_nothing():
    now = datetime.now(timezone.utc)
    device_id = await _seed_row(next_poll_at=now + timedelta(minutes=5))

    await apply_reservation_event_tiers(
        TestSessionLocal,
        "reservation.provision_requested",
        {"device_ids": [str(device_id)]},
    )

    assert (await _get_row(device_id)).poll_tier == TIER_IDLE


@pytest.mark.asyncio
async def test_handle_reservation_event_applies_tiers():
    """The consumer drives the tier transition: handle_reservation_event hands
    the event to apply_reservation_event_tiers before provisioning."""
    from app.services.nats_consumer import handle_reservation_event

    event = {
        "event": "reservation.completed",
        "reservation_id": str(uuid.uuid4()),
        "user_id": str(uuid.uuid4()),
        "device_ids": [str(uuid.uuid4())],
    }
    with (
        patch(
            "app.services.nats_consumer.apply_reservation_event_tiers",
            new_callable=AsyncMock,
        ) as tiers,
        # reservation.completed is terminal: phase 6 routes teardown through the
        # ledger-driven pass, not the device-set executors.
        patch(
            "app.services.nats_consumer._teardown_from_ledgers",
            new_callable=AsyncMock,
        ),
        patch(
            "app.services.nats_consumer._execute_dynamic_teardown",
            new_callable=AsyncMock,
        ),
        patch(
            "app.services.l1_assignment_service.freeze_reservation_wiring",
            new_callable=AsyncMock,
        ),
    ):
        session_ctx = _noop_get_db_session
        await handle_reservation_event(event, session_ctx)
        tiers.assert_awaited_once_with(session_ctx, "reservation.completed", event)


@pytest.mark.asyncio
async def test_handle_reservation_event_survives_tier_failure():
    """A tier-transition failure is swallowed: provisioning still runs and the
    handler does not raise (so the message is not NAK'd for a cadence hint)."""
    from app.services.nats_consumer import handle_reservation_event

    event = {
        "event": "reservation.completed",
        "reservation_id": str(uuid.uuid4()),
        "user_id": str(uuid.uuid4()),
        "device_ids": [str(uuid.uuid4())],
    }
    with (
        patch(
            "app.services.nats_consumer.apply_reservation_event_tiers",
            new_callable=AsyncMock,
            side_effect=RuntimeError("tier update broke"),
        ),
        # reservation.completed is terminal: the main work after the tier hint is the
        # ledger-driven teardown (phase 6); assert it still runs despite the tier failure.
        patch(
            "app.services.nats_consumer._teardown_from_ledgers",
            new_callable=AsyncMock,
        ) as teardown,
        patch(
            "app.services.nats_consumer._execute_dynamic_teardown",
            new_callable=AsyncMock,
        ),
        patch(
            "app.services.l1_assignment_service.freeze_reservation_wiring",
            new_callable=AsyncMock,
        ),
    ):
        await handle_reservation_event(event, _noop_get_db_session)
        teardown.assert_awaited_once()


# --- Per-tick structured log ---


@pytest.mark.asyncio
async def test_tick_emits_structured_log(monkeypatch, caplog):
    now = datetime.now(timezone.utc)
    for _ in range(2):
        await _seed_row(next_poll_at=now - timedelta(seconds=10))

    monkeypatch.setattr(health_scheduler, "fire_poll", AsyncMock())
    with caplog.at_level(logging.INFO, logger="app.services.health_scheduler"):
        await run_tick(TestSessionLocal, client=None)

    ticks = [r for r in caplog.records if r.getMessage() == "health_tick"]
    assert len(ticks) == 1
    record = ticks[0]
    assert record.rows_due == 2
    assert record.rows_unregistered == 0
    assert record.rows_claimed == 2
    assert record.polls_fired == 2
    # k=1 (default): the second poll had to wait behind the semaphore.
    assert record.polls_deferred == 1


# --- Poller-only run mode ---


def test_mount_api_routers_default_mounts_everything(monkeypatch):
    from app import main as main_module
    from fastapi import FastAPI

    monkeypatch.setattr(main_module.settings, "execution_poller_only", False)
    app = FastAPI()
    baseline = len(app.routes)
    assert main_module.mount_api_routers(app) is True
    assert len(app.routes) > baseline


def test_mount_api_routers_poller_only_mounts_nothing(monkeypatch):
    from app import main as main_module
    from fastapi import FastAPI

    monkeypatch.setattr(main_module.settings, "execution_poller_only", True)
    app = FastAPI()
    baseline = len(app.routes)
    assert main_module.mount_api_routers(app) is False
    assert len(app.routes) == baseline


# --- QA-pass regressions (post-review hardening) ---


@pytest.mark.asyncio
async def test_in_use_transition_survives_seeder_insert_race():
    """The registry seeder inserting the row between the tier UPDATE and the
    missing-row INSERT must not cost the device its in-use tier: the handler
    re-applies the tier UPDATE against the row that won the insert race,
    instead of swallowing the conflict and leaving the device idle for the
    whole reservation."""
    device_id = uuid.uuid4()
    commits = {"n": 0}

    @asynccontextmanager
    async def racing_factory():
        async with TestSessionLocal() as db:
            real_commit = db.commit

            async def commit():
                commits["n"] += 1
                if commits["n"] == 2:
                    # Commit 1 is the bulk tier UPDATE; commit 2 is the
                    # missing-row INSERT. The seeder's idle row lands here,
                    # after the existence SELECT saw nothing, so the INSERT
                    # hits a real primary-key conflict.
                    async with TestSessionLocal() as other:
                        other.add(
                            DeviceHealthStatus(
                                device_id=device_id,
                                next_poll_at=datetime.now(timezone.utc),
                                poll_tier=TIER_IDLE,
                            )
                        )
                        await other.commit()
                await real_commit()

            db.commit = commit
            yield db

    await apply_tier_transition(racing_factory, [str(device_id)], TIER_IN_USE)

    row = await _get_row(device_id)
    assert row is not None
    assert row.poll_tier == TIER_IN_USE
    # Three commits: UPDATE, failed INSERT, re-applied UPDATE.
    assert commits["n"] == 3


@pytest.mark.asyncio
async def test_reservation_event_redelivery_is_idempotent(monkeypatch):
    """A redelivered lifecycle event re-applies the same tier and does not
    move an already-shortened schedule (the CASE only ever pulls earlier)."""
    monkeypatch.setattr(health_scheduler.settings, "health_poll_in_use_interval_seconds", 60)
    now = datetime.now(timezone.utc)
    device_id = await _seed_row(next_poll_at=now + timedelta(hours=1))
    event = {"device_ids": [str(device_id)]}

    await apply_reservation_event_tiers(TestSessionLocal, "reservation.created", event)
    first = await _get_row(device_id)
    first_next = _as_utc(first.next_poll_at)
    assert first.poll_tier == TIER_IN_USE

    await apply_reservation_event_tiers(TestSessionLocal, "reservation.created", event)
    second = await _get_row(device_id)
    assert second.poll_tier == TIER_IN_USE
    assert abs((_as_utc(second.next_poll_at) - first_next).total_seconds()) < 1


@pytest.mark.asyncio
async def test_rows_due_counts_the_backlog_of_both_kinds_past_both_limits(monkeypatch, caplog):
    """rows_due is every due row and rows_unregistered those outside the registry,
    neither cut to what the tick takes, so the polls a tick left waiting are
    rows_due - rows_unregistered - polls_fired. A row not due counts in neither."""
    monkeypatch.setattr(health_scheduler.settings, "health_poll_batch_size", 2)
    monkeypatch.setattr(health_scheduler, "UNREGISTERED_ROWS_PER_TICK", 1)
    monkeypatch.setattr(
        health_scheduler, "ask_inventory_about", AsyncMock(return_value=DevicesAnswer())
    )
    now = datetime.now(timezone.utc)
    for interval in (60, 60, 60, None, None):
        await _seed_row(next_poll_at=now - timedelta(seconds=10), registry_interval=interval)
    for interval in (60, None):
        await _seed_row(next_poll_at=now + timedelta(hours=1), registry_interval=interval)

    monkeypatch.setattr(health_scheduler, "fire_poll", AsyncMock())
    with caplog.at_level(logging.INFO, logger="app.services.health_scheduler"):
        stats = await run_tick(TestSessionLocal, client=None)

    assert (stats["rows_due"], stats["rows_unregistered"], stats["polls_fired"]) == (5, 2, 2)
    (record,) = [r for r in caplog.records if r.getMessage() == "health_tick"]
    assert (record.rows_due, record.rows_unregistered, record.polls_fired) == (5, 2, 2)


def test_concurrency_over_thread_pool_warns(monkeypatch, caplog):
    """max_concurrency above the shared default executor cannot actually run
    in parallel; the scheduler must call the foot-gun out at startup."""
    cap = health_scheduler._default_executor_cap()
    monkeypatch.setattr(health_scheduler.settings, "health_poll_max_concurrency", cap + 1)
    with caplog.at_level(logging.WARNING, logger="app.services.health_scheduler"):
        health_scheduler._warn_if_concurrency_exceeds_pool()
    assert any("health_poll_max_concurrency" in r.getMessage() for r in caplog.records)


def test_concurrency_at_pool_size_does_not_warn(monkeypatch, caplog):
    cap = health_scheduler._default_executor_cap()
    monkeypatch.setattr(health_scheduler.settings, "health_poll_max_concurrency", cap)
    with caplog.at_level(logging.WARNING, logger="app.services.health_scheduler"):
        health_scheduler._warn_if_concurrency_exceeds_pool()
    assert not caplog.records
