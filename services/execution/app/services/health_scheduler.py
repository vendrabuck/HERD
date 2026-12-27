"""Periodic device health-polling loop (ROADMAP #13 iter 1).

Reuses the driver login/status/logout sequence that on-demand
POST /device-check already runs. A poll writes one ExecutionRun row per
driver action it runs, each with initiator `health_poll`: three when login
succeeds (login, status, logout), one when login fails, and none when the
device or its template cannot be read, a device answered with its field_data
withheld included (`fire_poll`, OPS-POLL-7). It updates
a single device_health_status row with the latest snapshot and the
scheduler's bookkeeping.

The scheduler refreshes its "which devices to poll" registry from
inventory's /devices/health-config endpoint every
`health_poll_registry_refresh_seconds` (default 300), so adding or changing a
poll_interval_seconds on a device or template takes effect within
roughly five minutes without thrashing inventory: each read also pulls closer the next
poll of a registered device that is further away than its interval allows
(`_pull_polls_closer`, issue #2276), and makes due the row of one that was never polled
(issue #2277). Between two reads it learns the
interval of a device whose row is due from the answer that says whether the device
exists, so an old registry puts off no poll (issue #2216).

Race safety mirrors `inventory.apply_scheduler`:
SELECT ... FOR UPDATE SKIP LOCKED to fetch due rows, then a
conditional UPDATE that pushes next_poll_at forward by a five-minute
"claim window" before firing, and writes that time to claimed_until too. If the
poll crashes mid-flight, the
window expires and the row becomes due again. The claim doubles as the
multi-replica guard (issue #24): concurrent pollers against one schema
each win a disjoint set of rows, so poller replicas scale horizontally.

Fleet-scale bounds (issue #24): each tick claims at most
`health_poll_batch_size` due rows of devices in the registry and runs at most
`health_poll_max_concurrency` polls (driver subprocesses) at once. Rows of devices
outside the registry take none of that batch: a tick takes up to
`UNREGISTERED_ROWS_PER_TICK` of them beside it and asks inventory about them (issue
#2189). One whose device has a poll interval joins the registry there and then.
Devices carry a persisted polling tier ("idle" or "in_use") flipped by
the reservation lifecycle events the NATS consumer already processes;
`health_poll_in_use_interval_seconds` / `health_poll_idle_interval_seconds`
override the registry-resolved interval per tier, with 0 (the default)
meaning no override.

Fleet-scale template cache (issue #316): a lab that shares a handful of
templates across many devices otherwise re-fetches the same template from
inventory on every single poll. `_fetch_template_cached` caches a fetched
template by template_id for `template_cache_ttl_seconds` (default 300).

A row does not outlive its device (issue #2134): when a row comes due and inventory
says the device does not exist (`device_absence.devices_absent_from_inventory`), the
row is removed by one statement guarded on the claim. That covers a device still in
the cached registry (its device read answers 404) and one that is not, which is how
most deleted devices are met, since the registry drops them on its next refresh. That
refresh makes due every row outside the registry that is more than one refresh away
(`_make_unregistered_rows_due`), so the wait does not depend on the poll interval or
the backoff the device had.

This module never raises out of the loop; a poll that crashes is
logged and the row resweeps on the next tick.
"""

from __future__ import annotations

import asyncio
import logging
import random
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import HTTPException
from herd_common.outbox import enqueue_event
from herd_common.timeutil import to_utc_instant
from herd_common.upstream_body import (
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_uuid_text,
    read_json_body,
)
from sqlalchemy import case, delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import settings
from app.models.device_health_status import DeviceHealthStatus
from app.models.execution_run import RunInitiator
from app.models.outbox import OutboxEvent
from app.services.device_absence import ask_inventory_about, devices_absent_from_inventory
from app.services.device_names import INVENTORY_BATCH_MAX_IDS
from app.services.execution_service import (
    fetch_device,
    fetch_template,
    run_driver_action,
    status_output_says_unreachable,
)
from app.services.worker_pool import worker_pool_size

# ROADMAP #13 iter 2: NATS stream + subject for health-transition events.
# Publisher mirrors the inline `_publish_nats_event` helper from
# reservations (services/reservations/app/services/reservation_service.py).
HEALTH_NATS_SUBJECT = "herd.health.status_changed"

logger = logging.getLogger(__name__)

# A system-poll sentinel: scheduled polls have no real user, but
# ExecutionRun.user_id is NOT NULL. The all-zero UUID is unambiguous
# and easy to filter out of audit views.
SYSTEM_POLL_USER_ID = uuid.UUID(int=0)

# Five-minute claim window: when we claim a due row, push next_poll_at
# forward by this much before firing. If the poll crashes, the row
# becomes due again after the window expires.
CLAIM_WINDOW = timedelta(minutes=5)

# Rows one transaction of a registry refresh takes (`_make_unregistered_rows_due`,
# `_pull_polls_closer`).
MAKE_DUE_CHUNK = 500

# Ids one locking statement of `_due_rows` names.
DUE_ROWS_CHUNK = 500

# Due rows of devices outside the registry one tick takes, apart from
# `health_poll_batch_size` (issue #2189): what one request to inventory can ask about.
UNREGISTERED_ROWS_PER_TICK = INVENTORY_BATCH_MAX_IDS


def _default_executor_cap() -> int:
    """The default executor's size on this host: the worker pool the lifespan
    starts (`worker_pool.worker_pool_size`, min(32, cpus + 4)).

    Polls run their driver subprocesses via asyncio.to_thread on that shared
    pool, so a configured health_poll_max_concurrency above this cap cannot
    actually run in parallel; run_health_scheduler_loop warns at startup when it
    is exceeded.
    """
    return worker_pool_size()


def _warn_if_concurrency_exceeds_pool() -> None:
    """Startup guard for the over-admission foot-gun (issue #24 QA).

    Polls run their driver subprocesses through asyncio.to_thread, which
    shares the default executor with every other to_thread caller in the
    service. Admitting more polls than the pool can run leaves the excess
    claimed-but-queued; a poll starved past the CLAIM_WINDOW gets re-claimed
    by a peer replica and double-polled, defeating the bound the setting
    exists to provide.
    """
    executor_cap = _default_executor_cap()
    if settings.health_poll_max_concurrency > executor_cap:
        logger.warning(
            "health_poll_max_concurrency=%s exceeds the default thread pool "
            "(%s workers on this host); polls above the pool size will queue "
            "while claimed. Keep the setting at or below %s, or scale poller "
            "replicas instead.",
            settings.health_poll_max_concurrency,
            executor_cap,
            executor_cap,
        )


# Polling tiers (issue #24). A device moves to IN_USE on reservation
# created/updated and back to IDLE on completed/cancelled/failed, driven
# by the reservation lifecycle events this service already consumes.
TIER_IDLE = "idle"
TIER_IN_USE = "in_use"

# Which consumed reservation events flip a reservation's devices to which
# tier. reservation.updated is handled separately (post-edit device set to
# in-use, removed devices to idle), so it appears in neither set.
TIER_IN_USE_EVENTS = {"reservation.created"}
TIER_IDLE_EVENTS = {
    "reservation.completed",
    "reservation.cancelled",
    "reservation.failed",
}


# --- Registry: which devices to poll ---


# Module-level cache. The loop refreshes this; readers (fire_poll) read
# it under no lock since dict reads/writes are atomic in CPython.
_registry: dict[uuid.UUID, int] = {}
_registry_last_refresh: datetime | None = None


# The shortest interval a registry row may carry: inventory's own floor,
# MIN_POLL_INTERVAL_SECONDS (INV-POLL-1), which refuses a shorter one on every write.
# A constant beside its one reader, not the tick setting, which an operator may lower
# without lowering the floor. tests/unit/test_poll_floor_parity.py keeps the two equal.
MIN_REGISTRY_INTERVAL_SECONDS = 30


async def _fetch_registry(client: httpx.AsyncClient) -> dict[uuid.UUID, int] | None:
    """Fetch the device-id -> resolved-interval map from inventory.

    Returns None on any failure so callers can leave the existing cache
    in place. Closed-default beats wiping the registry on a transient
    inventory blip. A body `read_json_body` refuses, or that is not a list, is such a
    failure, and so is a list of rows of which not one is usable, unless each is readable
    and only its interval is below the floor: read as an empty registry, it would stop
    every poll (issue #2032). An empty list, and a list of readable rows below the floor,
    is an honest answer with nothing to poll. A row is usable when it is an object with a
    UUID `device_id` and a JSON integer `resolved_interval_seconds` at or above
    MIN_REGISTRY_INTERVAL_SECONDS; every other row of an answer that is taken is skipped
    and counted in one warning. No log line holds anything the answer held.
    """
    if not settings.internal_api_token:
        logger.warning("health scheduler: INTERNAL_API_TOKEN unset; cannot fetch registry")
        return None
    url = f"{settings.inventory_service_url.rstrip('/')}/devices/health-config"
    headers = {"X-Internal-Token": settings.internal_api_token}
    try:
        resp = await client.get(url, headers=headers, timeout=10.0)
    except httpx.HTTPError as exc:
        logger.warning("health scheduler: registry fetch failed (%s)", type(exc).__name__)
        return None
    if resp.status_code != 200:
        logger.warning("health scheduler: registry fetch answered %d", resp.status_code)
        return None
    try:
        rows = read_json_body(resp, expect=list)
        usable = [row for row in rows if _usable_registry_row(row)]
        if not usable and not all(_readable_registry_row(row) for row in rows):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except UpstreamBodyUnusable as exc:
        logger.warning("health scheduler: registry answer unusable (%s)", exc.reason)
        return None
    if len(usable) < len(rows):
        logger.warning(
            "health scheduler: skipped %d of %d registry rows without a usable id or interval",
            len(rows) - len(usable),
            len(rows),
        )
    return {uuid.UUID(row["device_id"]): row["resolved_interval_seconds"] for row in usable}


def _readable_registry_row(row: object) -> bool:
    """A UUID `device_id` and a JSON integer interval, whatever the integer's size."""
    if not isinstance(row, dict) or not is_uuid_text(row.get("device_id")):
        return False
    return _readable_interval(row.get("resolved_interval_seconds"))


def _usable_registry_row(row: object) -> bool:
    return _readable_registry_row(row) and _usable_interval(row["resolved_interval_seconds"])


def _readable_interval(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _usable_interval(value: object) -> bool:
    """THE test of an interval inventory sent, in a registry row or a batch entry."""
    return _readable_interval(value) and value >= MIN_REGISTRY_INTERVAL_SECONDS


def _usable_intervals(intervals: dict[uuid.UUID, object]) -> dict[uuid.UUID, int]:
    """The entries of a batch answer's `intervals` a registry read would keep.

    Null says the device has no interval. Any other value that is not usable is skipped
    and counted in one warning, as a registry row is, and the warning holds no value.
    """
    usable = {d: value for d, value in intervals.items() if _usable_interval(value)}
    skipped = sum(value is not None for value in intervals.values()) - len(usable)
    if skipped:
        logger.warning(
            "health scheduler: skipped %d of %d devices asked about whose poll interval "
            "is not usable",
            skipped,
            len(intervals),
        )
    return usable


async def _refresh_registry_if_due(
    client: httpx.AsyncClient,
    now: datetime,
    db: AsyncSession,
) -> None:
    """Refresh the cached registry on the configured cadence, seed missing rows, make
    due the far-off rows of devices the registry does not list, and pull closer the next
    poll of a listed device that is further away than its interval allows or that would
    be its first.

    Updates _registry in place. Any device newly present in the registry
    without a device_health_status row gets a stub inserted with
    last_status='UNKNOWN' and next_poll_at=now, so it polls on the next tick. The
    rows of devices outside the registry are `_make_unregistered_rows_due`'s, the other
    rows `_pull_polls_closer`'s. A failed fetch changes no row.
    """
    global _registry_last_refresh
    refresh_seconds = settings.health_poll_registry_refresh_seconds
    if (
        _registry_last_refresh is not None
        and (now - _registry_last_refresh).total_seconds() < refresh_seconds
    ):
        return
    fetched = await _fetch_registry(client)
    if fetched is None:
        return
    _registry.clear()
    _registry.update(fetched)
    _registry_last_refresh = now
    await _seed_missing_status_rows(db, fetched.keys(), now)
    await _make_unregistered_rows_due(db, fetched.keys(), now)
    await _pull_polls_closer(db, fetched, now)


async def _seed_missing_status_rows(
    db: AsyncSession,
    device_ids,
    now: datetime,
) -> None:
    """Insert stub device_health_status rows for any device not yet tracked.

    Only devices without a row are inserted: an insert that meets a row waits for a
    transaction that is updating it, ON CONFLICT DO NOTHING or not, so naming every
    registered device made the refresh wait for any booking.

    Uses Postgres ON CONFLICT DO NOTHING. On SQLite (test backend) the
    pg_insert form falls back to a plain INSERT and we catch IntegrityError
    per row instead. Either way, the contract is "this device now has a row
    that is immediately due to poll."
    """
    if not device_ids:
        return
    try:
        have = set((await db.execute(select(DeviceHealthStatus.device_id))).scalars())
        device_ids = [did for did in device_ids if did not in have]
        if not device_ids:
            return
        await db.execute(
            pg_insert(DeviceHealthStatus)
            .values([{"device_id": did, "next_poll_at": now} for did in device_ids])
            .on_conflict_do_nothing(index_elements=["device_id"])
        )
        await db.commit()
        return
    except Exception:
        # SQLite path: fall back to one-by-one insert with IntegrityError swallow.
        await db.rollback()
    for did in device_ids:
        try:
            db.add(DeviceHealthStatus(device_id=did, next_poll_at=now))
            await db.commit()
        except IntegrityError:
            await db.rollback()
        except Exception:
            await db.rollback()
            logger.exception("seed_missing_status_rows: failed for %s", did)


async def _make_unregistered_rows_due(db: AsyncSession, registered, now: datetime) -> None:
    """Make due now each row outside the registry that is over one refresh away (OPS-POLL-16).

    Such a row was normally scheduled while its device was polled; the device was
    deleted since, or has no interval any more. The tick asks inventory which
    (OPS-POLL-4), and keeps an existing device's row one refresh away from then on, so a
    row is made due here once and not again at every refresh.

    SKIP LOCKED: this transaction never waits for a row lock, so it cannot deadlock
    with a tier transition that updates several rows at once. A row it skips, and every
    row left by a failure, is taken at the next refresh. Never raises: on a failure the
    caller closes the session, which rolls back.
    """
    horizon = now + timedelta(seconds=settings.health_poll_registry_refresh_seconds)
    far_off = DeviceHealthStatus.next_poll_at > horizon
    try:
        found = await db.execute(select(DeviceHealthStatus.device_id).where(far_off))
        ids = [d for d in found.scalars() if d not in registered]
        for start in range(0, len(ids), MAKE_DUE_CHUNK):
            taken = await db.execute(
                select(DeviceHealthStatus.device_id)
                .where(DeviceHealthStatus.device_id.in_(ids[start : start + MAKE_DUE_CHUNK]))
                .where(far_off)
                .with_for_update(skip_locked=True)
            )
            await db.execute(
                update(DeviceHealthStatus)
                .where(DeviceHealthStatus.device_id.in_(taken.scalars().all()))
                .values(next_poll_at=now)
                .execution_options(synchronize_session=False)
            )
            await db.commit()
    except Exception as exc:
        logger.error(
            "health_rows_not_made_due: rows outside the registry keep their schedule "
            "until the next refresh (%s)",
            type(exc).__name__,
            extra={"action": "health_rows_not_made_due", "error_class": type(exc).__name__},
        )


def _not_claimed(now: datetime):
    """The row condition "no poll of this row is running at `now`" (OPS-POLL-5)."""
    return or_(DeviceHealthStatus.claimed_until.is_(None), DeviceHealthStatus.claimed_until <= now)


async def _pull_polls_closer(
    db: AsyncSession, intervals: dict[uuid.UUID, int], tick_now: datetime
) -> None:
    """Pull closer each registered row whose next poll is too far away (OPS-POLL-17).

    Too far is further than a poll that ended now could put it: one effective interval,
    or the longest backoff for the row's failure count. Such a row is given the time a
    poll that ended now would give it, so a backoff is recomputed from the interval and
    never dropped. The rule reads the row and the interval alone, not what the registry
    held before, so it also finds a change made while this poller was down, and a row a
    peer scheduled with an older registry. A row scheduled with the interval and the
    settings in force is never too far, so a refresh with nothing changed writes nothing.

    A row never polled has no poll to count an interval from, so any wait is too far. It
    was normally put off while its device had no interval, or while inventory did not say
    that it had one, or its due time was not given back (OPS-POLL-4). It is made due at
    `tick_now`, the time of the tick this refresh is part of, so that tick can poll it, as
    a row `_seed_missing_status_rows` inserts (issue #2277). A due row is not taken, so
    this happens once and the row keeps its place among the due rows.

    A row whose poll is running is left alone: that poll schedules the next one. Its
    `next_poll_at` alone does not tell it from a row on a five-minute interval, nor
    `last_polled_at` a first poll that is running from a row put off, hence
    `claimed_until`.

    Locks, chunks, and failures are as in `_make_unregistered_rows_due`: SKIP LOCKED, so
    it never waits for a row lock; what is left is taken at the next refresh.
    """

    def _pulled(rows, now: datetime) -> dict[uuid.UUID, datetime]:
        closer = {}
        for device_id, next_poll_at, last_polled_at, failures, tier in rows:
            if device_id not in intervals:
                continue
            if last_polled_at is None:
                closer[device_id] = tick_now
                continue
            interval = _effective_interval(intervals[device_id], tier)
            _, longest = _poll_wait(interval, failures)
            if to_utc_instant(next_poll_at) > now + timedelta(seconds=longest):
                closer[device_id] = _next_poll_at(interval, failures, now)
        return closer

    def _scheduled(now: datetime):
        return (
            select(
                DeviceHealthStatus.device_id,
                DeviceHealthStatus.next_poll_at,
                DeviceHealthStatus.last_polled_at,
                DeviceHealthStatus.consecutive_failures,
                DeviceHealthStatus.poll_tier,
            )
            .where(DeviceHealthStatus.next_poll_at > now)
            .where(_not_claimed(now))
        )

    try:
        # The step before may have failed and left its transaction open.
        await db.rollback()
        now = datetime.now(timezone.utc)
        ids = list(_pulled(await db.execute(_scheduled(now)), now))
        for start in range(0, len(ids), MAKE_DUE_CHUNK):
            chunk = ids[start : start + MAKE_DUE_CHUNK]
            now = datetime.now(timezone.utc)
            locked = await db.execute(
                _scheduled(now)
                .where(DeviceHealthStatus.device_id.in_(chunk))
                .with_for_update(skip_locked=True)
            )
            closer = _pulled(locked, now)
            if closer:
                await db.execute(
                    update(DeviceHealthStatus),
                    [{"device_id": d, "next_poll_at": at} for d, at in closer.items()],
                )
            await db.commit()
    except Exception as exc:
        logger.error(
            "health_polls_not_pulled_closer: a shortened poll interval, or a first poll that "
            "was put off, waits for the next refresh (%s)",
            type(exc).__name__,
            extra={"action": "health_polls_not_pulled_closer", "error_class": type(exc).__name__},
        )


# --- Template cache: fleet-scale polls of devices sharing a template
# should not each hit inventory (issue #316) ---

# Same style as the registry cache above: a module-level dict, read/written
# with no lock since dict access is atomic in CPython. Keyed by template_id,
# storing (template_data, fetched_at) so a hit within
# settings.template_cache_ttl_seconds skips the inventory round trip.
#
# This wraps fetch_template only for the health-poll path rather than
# changing execution_service.fetch_template itself: that function is also
# called from the on-demand executions router (manual execute, schedule,
# provisioning) and from the NATS consumer's own separate cache, where a
# just-edited template should be visible on the very next call. The health
# poller tolerates a few minutes of staleness (it already tolerates the
# registry's own refresh lag on the same cadence); those other call sites
# should not silently inherit a TTL they were not asked for.
_template_cache: dict[str, tuple[dict, datetime]] = {}


async def _fetch_template_cached(template_id: str, now: datetime) -> dict:
    """fetch_template with a short-TTL cache, scoped to the health-poll path.

    A cache hit within `template_cache_ttl_seconds` returns the stored
    template without calling inventory. A miss or expired entry calls
    through to `fetch_template` and refreshes the cache on success.

    fetch_template raises (HTTPException, 404 or 503-wrapped) on failure;
    that exception propagates here unchanged and nothing is written to the
    cache, so a failed fetch is never cached as a permanent negative. The
    next poll simply tries again, exactly like the pre-cache behavior.
    """
    cached = _template_cache.get(template_id)
    if cached is not None:
        data, fetched_at = cached
        if (now - fetched_at).total_seconds() < settings.template_cache_ttl_seconds:
            return data
    data = await fetch_template(template_id)
    _template_cache[template_id] = (data, now)
    return data


# --- Tick: pick due rows, claim, fire ---


async def _due_ids(db: AsyncSession, now: datetime) -> list[uuid.UUID]:
    """The device ids of every due row, oldest due first, read without a lock.

    The registry is in this process and not in the database, so the tick sorts the due
    rows into registered and not here, before any limit applies (issue #2189).
    """
    result = await db.execute(
        select(DeviceHealthStatus.device_id)
        .where(DeviceHealthStatus.next_poll_at <= now)
        .order_by(DeviceHealthStatus.next_poll_at.asc())
    )
    return list(result.scalars().all())


async def _due_rows(
    db: AsyncSession, now: datetime, device_ids: list[uuid.UUID], limit: int
) -> list[DeviceHealthStatus]:
    """Lock up to `limit` still-due rows of `device_ids`, given oldest due first.

    SELECT ... FOR UPDATE SKIP LOCKED, the pattern of inventory.apply_scheduler._due_jobs.
    SQLite ignores FOR UPDATE; the conditional UPDATE in _claim_row is the actual
    race-safety guard of a poll. A row a peer replica holds or has already moved is
    passed over for the next one, so two ticks at once take different rows while there
    are enough of them. Rows past the limit stay due for later ticks or for a peer.
    """
    rows: list[DeviceHealthStatus] = []
    for start in range(0, len(device_ids), DUE_ROWS_CHUNK):
        if len(rows) >= limit:
            break
        found = await db.execute(
            select(DeviceHealthStatus)
            .where(DeviceHealthStatus.device_id.in_(device_ids[start : start + DUE_ROWS_CHUNK]))
            .where(DeviceHealthStatus.next_poll_at <= now)
            .order_by(DeviceHealthStatus.next_poll_at.asc())
            .limit(limit - len(rows))
            .with_for_update(skip_locked=True)
        )
        rows.extend(found.scalars().all())
    return rows


async def _claim_row(db: AsyncSession, device_id: uuid.UUID, now: datetime) -> bool:
    """Push next_poll_at by the claim window. Returns True iff we won the race.

    `claimed_until` gets the same time and says that a poll is running: next_poll_at
    alone looks like any row scheduled five minutes ahead. The poll clears it when it
    writes its outcome; after a crash it has passed when the row comes due again.

    Conditional update: only succeed if next_poll_at is still in the
    past. If another scheduler beat us, rowcount is 0 and we skip the
    poll. The claim is the source of truth for "this scheduler owns this
    row for the duration of the poll."
    """
    claim_until = now + CLAIM_WINDOW
    result = await db.execute(
        update(DeviceHealthStatus)
        .where(
            DeviceHealthStatus.device_id == device_id,
            DeviceHealthStatus.next_poll_at <= now,
        )
        .values(next_poll_at=claim_until, claimed_until=claim_until)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    return (result.rowcount or 0) > 0


class DeviceAbsentError(Exception):
    """Inventory says the polled device does not exist; the poll wrote nothing."""


async def _remove_rows_of_absent_devices(
    session_factory: async_sessionmaker[AsyncSession],
    device_ids,
    claimed_until: datetime,
) -> None:
    """Delete the health rows of devices inventory says do not exist (OPS-POLL-15).

    `claimed_until` is the `next_poll_at` the caller wrote when it took the rows. A row
    that no longer holds it was rescheduled by another writer since (a peer poller
    after the claim window, or a booking that pulled the poll earlier), so it is left
    to that schedule, whose poll asks again. One statement and one commit per device:
    holding one row lock at a time, a removal cannot deadlock with a tier transition
    that updates several rows at once. A removal that fails is logged and stops neither
    the others nor the tick; its row comes due again at `claimed_until`.
    """
    for device_id in device_ids:
        try:
            async with session_factory() as db:
                result = await db.execute(
                    delete(DeviceHealthStatus)
                    .where(
                        DeviceHealthStatus.device_id == device_id,
                        DeviceHealthStatus.next_poll_at == claimed_until,
                    )
                    .execution_options(synchronize_session=False)
                )
                await db.commit()
        except Exception as exc:
            logger.error(
                "health_row_removal_failed: device %s (%s)",
                device_id,
                type(exc).__name__,
                extra={
                    "action": "health_row_removal_failed",
                    "device_id": str(device_id),
                    "error_class": type(exc).__name__,
                },
            )
            continue
        if result.rowcount:
            logger.info(
                "health_row_removed: device %s does not exist in inventory",
                device_id,
                extra={
                    "action": "health_row_removed",
                    "device_id": str(device_id),
                    "reason": "device_absent",
                },
            )


async def _make_due_again(
    session_factory: async_sessionmaker[AsyncSession],
    taken: dict[uuid.UUID, tuple[datetime, datetime | None]],
) -> None:
    """Give back the due time of rows this tick put off whose devices are polled (OPS-POLL-4).

    `taken` maps each device to its row's `next_poll_at` and `last_polled_at` when the
    tick took it. The old due time, not the present, keeps the row's place among the due
    rows. Whatever moved the row meanwhile saw the tick's time and not the due one: a
    booking (OPS-TIER-3) pulls it to some interval from now, a peer's registry refresh
    (OPS-POLL-17) does too or, when the device was never polled, makes it due as of the
    peer's tick, and neither delays a row that is due. So the row gets its due time
    back whatever time it holds, unless a peer has polled it since or is polling it now,
    or it was made due earlier still.

    One statement and one commit per device, and a failure that stops nothing else, for
    the reasons `_remove_rows_of_absent_devices` gives; a row it fails on stays put off.
    """
    for device_id, (due, last_polled_at) in taken.items():
        try:
            async with session_factory() as db:
                await db.execute(
                    update(DeviceHealthStatus)
                    .where(
                        DeviceHealthStatus.device_id == device_id,
                        DeviceHealthStatus.next_poll_at > due,
                        DeviceHealthStatus.last_polled_at.is_not_distinct_from(last_polled_at),
                        _not_claimed(datetime.now(timezone.utc)),
                    )
                    .values(next_poll_at=due)
                    .execution_options(synchronize_session=False)
                )
                await db.commit()
        except Exception as exc:
            logger.error(
                "health_row_left_put_off: device %s (%s)",
                device_id,
                type(exc).__name__,
                extra={
                    "action": "health_row_left_put_off",
                    "device_id": str(device_id),
                    "error_class": type(exc).__name__,
                },
            )


# --- Tiered intervals (issue #24) ---


def _effective_interval(registry_interval: int, tier: str | None) -> int:
    """Resolve the poll interval for a device given its tier.

    A tier override of 0 (the default) means "no override": the
    registry-resolved interval (device or template poll_interval_seconds)
    applies unchanged, which is exactly the pre-tier behavior. An unknown or
    NULL tier is treated as idle, matching the column default.
    """
    if tier == TIER_IN_USE and settings.health_poll_in_use_interval_seconds > 0:
        return settings.health_poll_in_use_interval_seconds
    if tier != TIER_IN_USE and settings.health_poll_idle_interval_seconds > 0:
        return settings.health_poll_idle_interval_seconds
    return registry_interval


async def apply_tier_transition(session_factory, device_ids, tier: str) -> None:
    """Move a set of devices to a polling tier, persisted on their status rows.

    Moving to in-use with a configured in-use interval also pulls next_poll_at
    earlier (never later) so the faster cadence starts promptly rather than
    after the current idle interval elapses. A poll already in flight when the
    transition commits reschedules unconditionally on completion, so the
    shortening can be clobbered for that one cycle; the next poll resolves the
    in-use interval, so the cadence converges within one poll. Moving to idle
    never touches next_poll_at: the slower cadence takes effect when the next
    poll reschedules. A device with no status row yet (reserved before its
    first registry seed) gets one inserted for the in-use transition; its
    next tick that reaches it learns from inventory whether the device has a poll
    interval, and polls it on the in-use tier if so. A row inserted for a device deleted
    meanwhile is due at once, so the next tick that reaches it removes it.

    `session_factory` accepts either an async_sessionmaker or the NATS
    consumer's get_db_session convention; both yield a session via
    `async with session_factory() as db`.
    """
    if not device_ids:
        return
    ids: list[uuid.UUID] = []
    for did in device_ids:
        try:
            ids.append(uuid.UUID(str(did)))
        except (ValueError, TypeError):
            continue
    if not ids:
        return
    now = datetime.now(timezone.utc)
    values: dict = {"poll_tier": tier}
    if tier == TIER_IN_USE and settings.health_poll_in_use_interval_seconds > 0:
        target = now + timedelta(seconds=settings.health_poll_in_use_interval_seconds)
        values["next_poll_at"] = case(
            (DeviceHealthStatus.next_poll_at > target, target),
            else_=DeviceHealthStatus.next_poll_at,
        )
    async with session_factory() as db:
        await db.execute(
            update(DeviceHealthStatus)
            .where(DeviceHealthStatus.device_id.in_(ids))
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        if tier != TIER_IN_USE:
            return
        existing = await db.execute(
            select(DeviceHealthStatus.device_id).where(DeviceHealthStatus.device_id.in_(ids))
        )
        have = set(existing.scalars().all())
        for did in ids:
            if did in have:
                continue
            try:
                db.add(DeviceHealthStatus(device_id=did, next_poll_at=now, poll_tier=tier))
                await db.commit()
            except IntegrityError:
                # The registry seeder inserted this row (idle, its default)
                # between our UPDATE and this INSERT. Losing the insert race
                # must not lose the tier, or the device idles through its
                # whole reservation: re-apply the tier UPDATE now that the
                # row exists.
                await db.rollback()
                await db.execute(
                    update(DeviceHealthStatus)
                    .where(DeviceHealthStatus.device_id == did)
                    .values(**values)
                    .execution_options(synchronize_session=False)
                )
                await db.commit()


async def apply_reservation_event_tiers(session_factory, event_type: str, event_data: dict) -> None:
    """Map one consumed reservation lifecycle event onto tier transitions.

    created moves the reservation's devices to in-use; completed, cancelled,
    and failed move them back to idle (conflict detection guarantees a device
    is in at most one active reservation, so idling the whole set is safe).
    updated moves the post-edit device set to in-use and the removed devices
    to idle. Every transition is an absolute UPDATE, so a redelivered event
    re-applies the same tier idempotently.
    """
    if event_type == "reservation.updated":
        await apply_tier_transition(session_factory, event_data.get("device_ids", []), TIER_IN_USE)
        await apply_tier_transition(
            session_factory, event_data.get("removed_device_ids", []), TIER_IDLE
        )
    elif event_type in TIER_IN_USE_EVENTS:
        await apply_tier_transition(session_factory, event_data.get("device_ids", []), TIER_IN_USE)
    elif event_type in TIER_IDLE_EVENTS:
        await apply_tier_transition(session_factory, event_data.get("device_ids", []), TIER_IDLE)


def _poll_wait(interval_seconds: int, consecutive_failures: int) -> tuple[float, float]:
    """The shortest and the longest wait, in seconds, from a poll to the next one.

    Success and failures within the threshold both wait one interval. Failures past the
    threshold scale up with a bounded exponential plus jitter of up to half the interval,
    so an UNREACHABLE device does not generate a flood of ExecutionRun rows.
    """
    overflow = consecutive_failures - settings.health_poll_max_consecutive_failures
    if overflow <= 0:
        return interval_seconds, interval_seconds
    capped = min(interval_seconds * (2**overflow), settings.health_poll_backoff_cap_seconds)
    return capped, capped + interval_seconds / 2


def _next_poll_at(
    interval_seconds: int,
    consecutive_failures: int,
    now: datetime,
) -> datetime:
    """The next poll of a row whose poll ended at `now` (OPS-POLL-9)."""
    shortest, longest = _poll_wait(interval_seconds, consecutive_failures)
    return now + timedelta(seconds=shortest + random.uniform(0, longest - shortest))


def _decide_transition(
    *,
    old_failures: int,
    new_failures: int,
    threshold: int,
    failure_reported: bool,
) -> str | None:
    """Return 'bad_news', 'recovery', or None (OPS-POLL-11).

    Emit-on-Nth-failure dedupe: bad_news fires only when failures cross
    the threshold from below (so a flap that never accumulates `threshold`
    consecutive failures is silent). Recovery fires only when a poll succeeds
    after a failure that was reported (`failure_reported`, issue #2329). The count
    does not say that: the threshold can have changed since, and notifications
    can have been off.

    Edge case: if `health_poll_max_consecutive_failures` is lowered at
    runtime past a device that is already over it, no re-fire happens.
    Correct dedupe behavior.
    """
    if old_failures < threshold <= new_failures:
        return "bad_news"
    if failure_reported and new_failures == 0:
        return "recovery"
    return None


async def fire_poll(
    session_factory: async_sessionmaker[AsyncSession],
    device_id: uuid.UUID,
    interval_seconds: int,
    nc=None,
) -> None:
    """Run login/status/logout and update the health-status row.

    Each poll runs in a fresh session so the outer "due rows" session's
    locks are released between devices (matches apply_scheduler).
    Logout failure does not mask the real outcome.

    A `status` run that is not SUCCESS, or one that is SUCCESS but whose
    output reports the device unreachable
    (`execution_service.status_output_says_unreachable`, issue #1694), is
    DEGRADED and counts as a failed poll; the run row itself keeps its SUCCESS
    status. The device check (`POST /device-check`) reads the same predicate.

    If iter 2's notify path is enabled and the new consecutive_failures
    count crosses the bad-news threshold, or a poll succeeds after a failure
    that was reported, a health-transition
    event (subject `herd.health.status_changed`) is staged into the outbox
    in the SAME transaction as the status update, so the event exists iff
    the status change committed (issue #21). The relay (main.py) publishes
    it to NATS. `nc` is retained for call-site compatibility but is unused:
    publishing is now the relay's job, not fire_poll's.

    The template fetch goes through `_fetch_template_cached` (issue #316):
    devices sharing a template hit the module-level cache instead of
    inventory on every poll.

    Raises DeviceAbsentError, with nothing written, when the device read answers
    404 and inventory then says the device does not exist: the caller holds the
    row's claim, so it removes the row (issue #2134). A 404 inventory does not
    confirm, a 404 on the template, and every other failure are a failed poll.
    """
    started = datetime.now(timezone.utc)
    last_status = "UNKNOWN"
    last_run_id: uuid.UUID | None = None
    poll_failed = False
    device_data = None

    try:
        device_data = await fetch_device(device_id)
        template_data = await _fetch_template_cached(device_data["template_id"], started)
    except Exception as exc:
        if (
            device_data is None
            and isinstance(exc, HTTPException)
            and exc.status_code == 404
            and device_id in await devices_absent_from_inventory([device_id])
        ):
            raise DeviceAbsentError(str(device_id)) from None
        # The class name in `extra`, the exception text in the message only
        # (docs/specs/CONVENTIONS.md, "Log extras").
        logger.warning(
            "health_poll_failed: fetch for device %s failed (%s): %s",
            device_id,
            type(exc).__name__,
            exc,
            extra={
                "action": "health_poll_failed",
                "device_id": str(device_id),
                "error_class": type(exc).__name__,
            },
        )
        last_status = "UNREACHABLE"
        poll_failed = True
        device_data = None
        template_data = None

    if device_data and template_data:
        async with session_factory() as run_session:
            login_run = await run_driver_action(
                run_session,
                device_data,
                template_data,
                "login",
                SYSTEM_POLL_USER_ID,
                initiator=RunInitiator.HEALTH_POLL,
            )
            last_run_id = login_run.id
            if login_run.status != "SUCCESS":
                last_status = "UNREACHABLE"
                poll_failed = True
            else:
                status_run = await run_driver_action(
                    run_session,
                    device_data,
                    template_data,
                    "status",
                    SYSTEM_POLL_USER_ID,
                    initiator=RunInitiator.HEALTH_POLL,
                )
                last_run_id = status_run.id
                if status_run.status == "SUCCESS" and not status_output_says_unreachable(
                    status_run.output
                ):
                    last_status = "HEALTHY"
                else:
                    last_status = "DEGRADED"
                    poll_failed = True
                # Logout best-effort: failure here is recorded as a separate
                # ExecutionRun but does not mask the login/status outcome.
                try:
                    await run_driver_action(
                        run_session,
                        device_data,
                        template_data,
                        "logout",
                        SYSTEM_POLL_USER_ID,
                        initiator=RunInitiator.HEALTH_POLL,
                    )
                except Exception:
                    logger.warning(
                        "health_poll: logout raised for device %s; outcome stays %s",
                        device_id,
                        last_status,
                    )

    duration_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)

    # Update the health-status row in a fresh session so the run-session
    # commits do not interfere. Capture the pre-update state so the
    # transition check (iter 2) can fire only on threshold crossings, and
    # stage any health-transition event into the outbox BEFORE this session
    # commits, so the event row commits atomically with the status update
    # (issue #21). The relay (main.py) publishes the staged row to NATS.
    async with session_factory() as status_session:
        # Locked, so a peer cannot remove the row between this read and the commit.
        row = await status_session.get(DeviceHealthStatus, device_id, with_for_update=True)
        if row is None:
            # A claimed row is expected to be gone only when a peer removed it for a
            # device that does not exist (this poll outlived its claim window). Writing
            # it again would bring the deleted device back into the list.
            logger.info(
                "health_poll_row_gone: device %s has no health row; nothing written",
                device_id,
                extra={"action": "health_poll_row_gone", "device_id": str(device_id)},
            )
            return
        old_failures = row.consecutive_failures or 0
        old_status = row.last_status or "UNKNOWN"
        if poll_failed:
            row.consecutive_failures = old_failures + 1
        else:
            row.consecutive_failures = 0
        row.last_status = last_status
        row.last_run_id = last_run_id
        row.last_polled_at = datetime.now(timezone.utc)
        row.next_poll_at = _next_poll_at(
            interval_seconds, row.consecutive_failures, datetime.now(timezone.utc)
        )
        row.claimed_until = None
        new_failures = row.consecutive_failures
        notify = settings.health_poll_notify_enabled
        threshold = settings.health_poll_max_consecutive_failures
        # A failure not begun cannot have been reported: a poller of an earlier release that
        # ended the last one left the record as it was.
        failure_reported = row.failure_reported if old_failures else False
        if failure_reported is None:
            # Last polled by a release that did not record it: judged once, by the count
            # and the settings in force, which is what that release went by.
            failure_reported = notify and 0 < threshold <= old_failures

        # ROADMAP #13 iter 2 + issue #21: stage a health-transition event on a
        # bad-news / recovery transition into the outbox, in the SAME
        # transaction as the status update. The bad_news threshold is the same
        # value that controls the failure backoff, so the event aligns with the
        # scheduler's existing "device is in trouble" signal; recovery fires on
        # the first poll that succeeds after a bad_news. The
        # health_poll_notify_enabled flag still gates whether any event is
        # emitted at all.
        transition = None
        if notify:
            transition = _decide_transition(
                old_failures=old_failures,
                new_failures=new_failures,
                threshold=threshold,
                failure_reported=failure_reported,
            )
            if transition is not None:
                device_name = device_data.get("name") if device_data else None
                payload = {
                    "event": "device.health_transition",
                    "device_id": str(device_id),
                    "device_name": device_name or str(device_id),
                    "old_status": old_status,
                    "new_status": last_status,
                    "transition_kind": transition,
                    "consecutive_failures": new_failures,
                    "last_run_id": str(last_run_id) if last_run_id else None,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                await enqueue_event(status_session, OutboxEvent, HEALTH_NATS_SUBJECT, payload)
        # In the transaction that stages the bad_news, so it is true exactly when the
        # event exists; a good poll ends the failure, whether or not a recovery is sent.
        row.failure_reported = poll_failed and (failure_reported or transition == "bad_news")

        await status_session.commit()

    log_event = "health_poll_completed" if not poll_failed else "health_poll_failed"
    logger.info(
        log_event,
        extra={
            "action": log_event,
            "device_id": str(device_id),
            "last_status": last_status,
            "duration_ms": duration_ms,
        },
    )


# --- Tick and loop ---


async def run_tick(
    session_factory: async_sessionmaker[AsyncSession],
    client: httpx.AsyncClient | None,
    nc=None,
) -> dict:
    """One scheduler tick: refresh registry if due, claim, fire, report.

    At most `health_poll_batch_size` due rows of registered devices are considered and
    at most `health_poll_max_concurrency` polls run at once (issue #24). The claim is
    taken only AFTER the semaphore is acquired, so a row never sits claimed
    while waiting for a slot: the five-minute CLAIM_WINDOW only has to outlive
    one in-flight poll (bounded by the per-action driver timeouts, well under
    the window), and a peer poller replica that claims a still-waiting row
    simply wins the conditional update and this replica skips it. The tick
    awaits every poll before returning, so a single replica never overlaps
    its own ticks.

    A due row whose device is not in the registry is deferred one registry refresh, and
    inventory is asked about it. The row is removed when the device does not exist
    (OPS-POLL-15). When the answer names a usable poll interval, the registry was older
    than the interval: the device joins it, the row is due again as it was, and it
    competes for this tick's polls like any other (issue #2216). A tick takes up to
    `UNREGISTERED_ROWS_PER_TICK` of those rows, outside the batch, so their number
    never makes a poll wait for a later tick (issue #2189). It takes none until the
    registry has been read once: an empty registry then says nothing about a device,
    and the whole fleet would be asked about.

    Returns the tick stats that are also emitted as the `health_tick`
    structured log: rows_due (total due, unbounded by either limit),
    rows_unregistered (those of them outside the registry once inventory answered),
    rows_claimed, polls_fired, and polls_deferred (polls that found the semaphore full
    and had to wait).
    """
    now = datetime.now(timezone.utc)
    async with session_factory() as db:
        await _refresh_registry_if_due(client, now, db)

    stats = {
        "rows_due": 0,
        "rows_unregistered": 0,
        "rows_claimed": 0,
        "polls_fired": 0,
        "polls_deferred": 0,
    }
    unregistered: dict[uuid.UUID, tuple[datetime, datetime | None]] = {}
    deferred_until = now + timedelta(seconds=settings.health_poll_registry_refresh_seconds)
    async with session_factory() as db:
        due = await _due_ids(db, now)
        if _registry_last_refresh is not None:
            outside = [d for d in due if d not in _registry]
            unregistered = {
                row.device_id: (row.next_poll_at, row.last_polled_at)
                for row in await _due_rows(db, now, outside, UNREGISTERED_ROWS_PER_TICK)
            }
        if unregistered:
            # Not in the registry: no interval, deleted, or an interval newer than the
            # registry. Push next_poll_at far enough out that the row doesn't reappear
            # every tick; that push is also the claim the removal below is guarded on.
            # The rows are still locked by _due_rows, so this waits for nobody.
            await db.execute(
                update(DeviceHealthStatus)
                .where(DeviceHealthStatus.device_id.in_(list(unregistered)))
                .values(next_poll_at=deferred_until)
                .execution_options(synchronize_session=False)
            )
            await db.commit()

    if unregistered:
        # No row lock is held while inventory is asked.
        answer = await ask_inventory_about(unregistered)
        await _remove_rows_of_absent_devices(session_factory, answer.absent, deferred_until)
        learned = _usable_intervals(answer.intervals)
        _registry.update(learned)
        await _make_due_again(session_factory, {d: unregistered[d] for d in learned})

    intervals = {d: _registry[d] for d in due if d in _registry}
    stats["rows_due"] = len(due)
    stats["rows_unregistered"] = len(due) - len(intervals)
    async with session_factory() as db:
        to_fire = [
            (row.device_id, _effective_interval(intervals[row.device_id], row.poll_tier))
            for row in await _due_rows(db, now, list(intervals), settings.health_poll_batch_size)
        ]

    sem = asyncio.Semaphore(max(1, settings.health_poll_max_concurrency))

    async def _claim_and_fire(device_id: uuid.UUID, interval: int) -> None:
        if sem.locked():
            stats["polls_deferred"] += 1
        async with sem:
            async with session_factory() as db:
                claimed = await _claim_row(db, device_id, now)
            if not claimed:
                return
            stats["rows_claimed"] += 1
            stats["polls_fired"] += 1
            try:
                try:
                    await fire_poll(session_factory, device_id, interval, nc=nc)
                except DeviceAbsentError:
                    await _remove_rows_of_absent_devices(
                        session_factory, [device_id], now + CLAIM_WINDOW
                    )
            except Exception:
                logger.exception("fire_poll crashed for device %s", device_id)

    if to_fire:
        await asyncio.gather(*(_claim_and_fire(did, interval) for did, interval in to_fire))

    log = logger.info if stats["rows_due"] else logger.debug
    log(
        "health_tick",
        extra={
            "action": "health_tick",
            "rows_due": stats["rows_due"],
            "rows_unregistered": stats["rows_unregistered"],
            "rows_claimed": stats["rows_claimed"],
            "polls_fired": stats["polls_fired"],
            "polls_deferred": stats["polls_deferred"],
        },
    )
    return stats


async def run_health_scheduler_loop(
    session_factory: async_sessionmaker[AsyncSession],
    nc=None,
) -> None:
    """Long-running poll loop. Cancellable via task.cancel().

    Each tick refreshes the registry if due, then claims up to
    `health_poll_batch_size` due rows of registered devices and fires them under
    the `health_poll_max_concurrency` semaphore (see run_tick). Tick-level
    failures (e.g. DB unreachable) back off exponentially up to a cap; a
    healthy tick resets to the base interval.

    `nc` is passed through to `fire_poll` for call-site compatibility and
    is unused: health-transition events (iter 2) are staged in the outbox
    and published by the outbox relay, so None does not stop them;
    `health_poll_notify_enabled` alone decides whether they are staged.
    """
    base_interval = settings.health_poll_scheduler_tick_seconds
    max_backoff = max(base_interval * 10, 300)
    current_backoff = base_interval
    logger.info(
        "health scheduler started; tick=%ss refresh=%ss batch=%s concurrency=%s",
        base_interval,
        settings.health_poll_registry_refresh_seconds,
        settings.health_poll_batch_size,
        settings.health_poll_max_concurrency,
    )
    _warn_if_concurrency_exceeds_pool()
    while True:
        tick_failed = False
        try:
            async with httpx.AsyncClient() as client:
                await run_tick(session_factory, client, nc=nc)
        except asyncio.CancelledError:
            logger.info("health scheduler cancelled; exiting loop")
            raise
        except Exception:
            logger.exception("health scheduler tick failed")
            tick_failed = True

        current_backoff = min(current_backoff * 2, max_backoff) if tick_failed else base_interval
        try:
            await asyncio.sleep(current_backoff)
        except asyncio.CancelledError:
            raise


# --- Lifespan helpers ---


async def start_health_scheduler(app) -> None:
    """Start the scheduler as a background task on the FastAPI app.

    Stored under app.state.health_scheduler_task so the shutdown hook
    can cancel and await it. Passes `app.state.nats` to the loop for
    call-site compatibility only; the scheduler never publishes. A
    transition event is staged in the outbox in the same transaction as
    the status update (`fire_poll`), and the outbox relay publishes it.
    Without a NATS connection the scheduler still works and its
    transition events wait in the outbox, unpublished, until the relay
    has a connection (OPS-NATS-1: a failed connect needs a restart).
    """
    if not settings.health_poll_scheduler_enabled:
        logger.info("health scheduler disabled; skipping startup")
        return
    from app.database import AsyncSessionLocal

    nc = getattr(app.state, "nats", None)
    task = asyncio.create_task(run_health_scheduler_loop(AsyncSessionLocal, nc=nc))

    def _surface_crash(t: asyncio.Task) -> None:
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            logger.error("health scheduler task exited unexpectedly: %s", exc)

    task.add_done_callback(_surface_crash)
    app.state.health_scheduler_task = task


async def stop_health_scheduler(app) -> None:
    """Cancel the scheduler task on app shutdown."""
    task = getattr(app.state, "health_scheduler_task", None)
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
