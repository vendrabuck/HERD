"""The wiring lag sweep (issue #2107): apply a fork change whose wiring_changed pass
was lost, without a save, a replay, or anyone noticing.

A wiring_changed pass that cannot read an upstream is nacked, redelivered, and
dead-lettered at the fifth delivery (WIRE-CONSUME-10, WIRE-CONSUME-11). Nothing else
performs its removals until the reservation's next pass. This sweep closes that gap:
it compares each live reservation's `reservation_wiring_state.last_applied_fork_version`
with cabling's newest fork version and, once a version has been stored longer than the
consumer's redelivery window without being applied, runs the consumer's own full
reconcile for it (`reconcile_lagging_wiring`, which is the corroboration gate and
`handle_wiring_changed` with a delta-less event).

It runs once per loop of the wiring retry channel (`run_wiring_retry_loop`), after the
retry tick, so it needs no loop of its own. Per tick it costs one walk of cabling's
active-fork listing (`ACTIVE_FORKS_PAGE` forks a request) and one read of
`reservation_wiring_state` per `STATE_READ_CHUNK` listed reservations; only a
reservation whose lag is due costs more (a corroboration read and the reconcile's own
reads), and at most `LAG_RECONCILES_PER_TICK` of those run per tick.
"""

from __future__ import annotations

import logging
import math
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx
from herd_common.advisory_lock import advisory_key_from_string, xact_try_lock
from herd_common.jetstream import nak_delay
from herd_common.upstream_body import (
    LIST_UNENDED,
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_page_total,
    list_walk_pages,
    read_json_body,
)
from sqlalchemy import select

from app.config import settings
from app.models.reservation_wiring_state import ReservationWiringState
from app.services.nats_consumer import (
    NATS_ACK_WAIT_SECONDS,
    NATS_MAX_DELIVER,
    NATS_NAK_BACKOFF_SECONDS,
    WIRING_PASS_APPLIED,
    WIRING_PASS_UNVERIFIED,
    reconcile_lagging_wiring,
    wiring_pass_running,
)
from app.services.wiring.upstream import TransientUpstreamError, UpstreamReader, get_internal

logger = logging.getLogger(__name__)

# At most this many lagging reservations are reconciled per tick.
LAG_RECONCILES_PER_TICK = 5
# A reservation whose reconcile raised anything but TransientUpstreamError, or that
# reservations did not corroborate, waits base * 2**(failures - 1) seconds before its
# next attempt, capped here (one hour).
LAG_BACKOFF_CAP_SECONDS = 3600
# Forks asked for per request of cabling's listing (its own maximum).
ACTIVE_FORKS_PAGE = 1000
# Reservation ids per read of reservation_wiring_state.
STATE_READ_CHUNK = 1000
# The advisory-lock key prefix that keeps two replicas' sweeps off one reservation.
SWEEP_LOCK_PREFIX = "herd-execution-wiring-lag-sweep:"


def redelivery_window_seconds() -> int:
    """How long after a fork version is stored the sweep leaves it to the consumer.

    The nak delays of deliveries 1 to NATS_MAX_DELIVER - 1 (the waits before the
    redeliveries) plus NATS_MAX_DELIVER times NATS_ACK_WAIT_SECONDS: 1 + 5 + 15 + 60
    + 5 * 30 = 231 seconds at the defaults.
    """
    delays = sum(nak_delay(n, NATS_NAK_BACKOFF_SECONDS) for n in range(1, NATS_MAX_DELIVER))
    return delays + NATS_MAX_DELIVER * NATS_ACK_WAIT_SECONDS


@dataclass(frozen=True)
class LiveFork:
    """One entry of cabling's active-fork listing."""

    reservation_id: uuid.UUID
    version: int
    saved_at: datetime | None


@dataclass(frozen=True)
class AppliedState:
    """What execution recorded for a reservation: None for a missing row."""

    last_applied: int | None
    frozen: bool


def lag_due(
    fork: LiveFork, state: AppliedState | None, now: datetime, window_seconds: float
) -> bool:
    """The lag decision: whether `fork`'s newest version is owed a reconcile.

    True exactly when the reservation's wiring is not frozen, its last applied version
    is missing (no row, or a row with no version) or below the fork's version, and
    the fork's newest version was stored more than `window_seconds` before `now`. A
    fork whose stored time is unknown is never due.
    """
    if state is not None and state.frozen:
        return False
    applied = state.last_applied if state is not None else None
    if applied is not None and applied >= fork.version:
        return False
    if fork.saved_at is None:
        return False
    return (now - fork.saved_at).total_seconds() > window_seconds


@dataclass
class _Attempt:
    version: int
    failures: int = 0
    last_attempt: float = -math.inf
    not_before: float = -math.inf


@dataclass
class LagSweepMemory:
    """What one process remembers between ticks: per lagging reservation, the
    version it last tried, when, and how many tries in a row failed. A replica keeps
    its own and a restart starts it empty."""

    attempts: dict[uuid.UUID, _Attempt] = field(default_factory=dict)

    def entry(self, fork: LiveFork) -> _Attempt:
        attempt = self.attempts.get(fork.reservation_id)
        if attempt is None or attempt.version != fork.version:
            attempt = _Attempt(version=fork.version)
            self.attempts[fork.reservation_id] = attempt
        return attempt

    def keep_only(self, lagging: set[uuid.UUID]) -> None:
        for reservation_id in list(self.attempts):
            if reservation_id not in lagging:
                del self.attempts[reservation_id]


DEFAULT_MEMORY = LagSweepMemory()


def _parse_saved_at(value: object) -> datetime | None:
    if not isinstance(value, str):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise UpstreamBodyUnusable(WRONG_FIELD) from exc
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _live_fork(entry: object) -> LiveFork:
    """One listing entry, or UpstreamBodyUnusable. An entry with no `latest_saved_at`
    key (a cabling older than issue #2107) or a null one has no stored time."""
    if not isinstance(entry, dict):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    version = entry.get("latest_fork_version")
    raw_id = entry.get("reservation_id")
    if not isinstance(version, int) or isinstance(version, bool) or not isinstance(raw_id, str):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    try:
        reservation_id = uuid.UUID(raw_id)
    except ValueError as exc:
        raise UpstreamBodyUnusable(WRONG_FIELD) from exc
    raw_saved_at = entry.get("latest_saved_at")
    saved_at = None if raw_saved_at is None else _parse_saved_at(raw_saved_at)
    return LiveFork(reservation_id, version, saved_at)


async def fetch_live_forks(client) -> list[LiveFork]:
    """Every ACTIVE fork from cabling's `GET /internal/forks`, walked to its end.

    Raises TransientUpstreamError on a transport error or any status but 200, and
    UpstreamBodyUnusable on a body it cannot use or a walk that the page bound
    (`list_walk_pages`) cut before the listing ended.
    """
    forks: list[LiveFork] = []
    skip = 0
    for _page in list_walk_pages():
        resp = await get_internal(
            client,
            f"{settings.cabling_service_url}/internal/forks",
            what="list active forks",
            params={"skip": skip, "limit": ACTIVE_FORKS_PAGE},
            headers={"X-Internal-Token": settings.internal_api_token},
            timeout=10.0,
        )
        if resp.status_code != 200:
            raise TransientUpstreamError(f"list active forks: upstream {resp.status_code}")
        body = read_json_body(resp, expect=dict)
        entries = body.get("forks")
        if not isinstance(entries, list):
            raise UpstreamBodyUnusable(WRONG_FIELD)
        forks.extend(_live_fork(entry) for entry in entries)
        has_total = "total" in body
        total = body.get("total")
        if has_total and not is_page_total(total):
            raise UpstreamBodyUnusable(WRONG_FIELD)
        skip += ACTIVE_FORKS_PAGE
        if len(entries) < ACTIVE_FORKS_PAGE or (has_total and skip >= total):
            break
    else:
        raise UpstreamBodyUnusable(LIST_UNENDED)
    return forks


async def read_applied_states(
    get_db_session, reservation_ids: list[uuid.UUID]
) -> dict[uuid.UUID, AppliedState]:
    """The wiring state rows of `reservation_ids`, one read per STATE_READ_CHUNK ids."""
    states: dict[uuid.UUID, AppliedState] = {}
    for start in range(0, len(reservation_ids), STATE_READ_CHUNK):
        chunk = reservation_ids[start : start + STATE_READ_CHUNK]
        async with get_db_session() as db:
            rows = (
                await db.execute(
                    select(
                        ReservationWiringState.reservation_id,
                        ReservationWiringState.last_applied_fork_version,
                        ReservationWiringState.frozen,
                    ).where(ReservationWiringState.reservation_id.in_(chunk))
                )
            ).all()
        for reservation_id, last_applied, frozen in rows:
            states[reservation_id] = AppliedState(last_applied, bool(frozen))
    return states


@asynccontextmanager
async def sweep_slot(get_db_session, reservation_id: uuid.UUID):
    """Yield whether this replica holds the sweep's slot for `reservation_id`.

    A transaction-scoped advisory lock (`xact_try_lock`) taken in a session of its
    own and held, with no commit, until the block ends and the session closes, so a
    second replica's sweep is refused the same reservation while this one reconciles
    it. True with no SQL on a database that is not Postgres.
    """
    key = advisory_key_from_string(f"{SWEEP_LOCK_PREFIX}{reservation_id}")
    async with get_db_session() as db:
        yield await xact_try_lock(db, key)


def _backoff_seconds(failures: int) -> float:
    base = max(1, settings.wiring_retry_interval_seconds)
    return float(min(base * 2 ** (failures - 1), LAG_BACKOFF_CAP_SECONDS))


def _empty_stats() -> dict:
    return {
        "listing_unavailable": False,
        "live": 0,
        "lagging": 0,
        "attempted": 0,
        "reconciled": 0,
        "already_applied": 0,
        "busy": 0,
        "unverified": 0,
        "upstream_failed": 0,
        "failed": 0,
        "waiting": 0,
    }


async def run_wiring_lag_sweep(
    get_db_session,
    *,
    client=None,
    reader: UpstreamReader | None = None,
    memory: LagSweepMemory | None = None,
    now: datetime | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict:
    """One sweep: find the live reservations whose lag is due and reconcile up to
    LAG_RECONCILES_PER_TICK of them. Returns the counts; raises only a cancellation.

    Order: the reservations never tried for their current version first, oldest
    stored version first, then the least recently tried; a reservation in its back-off
    waits (`waiting`). Each reservation is tried on its own: whatever its reconcile
    raises is caught, so the others still run.
    """
    memory = memory if memory is not None else DEFAULT_MEMORY
    stats = _empty_stats()
    if client is None:
        async with httpx.AsyncClient() as own_client:
            return await run_wiring_lag_sweep(
                get_db_session,
                client=own_client,
                reader=reader,
                memory=memory,
                now=now,
                monotonic=monotonic,
            )

    try:
        forks = await fetch_live_forks(client)
    except (TransientUpstreamError, UpstreamBodyUnusable) as exc:
        stats["listing_unavailable"] = True
        logger.debug(
            "wiring lag sweep: cabling's fork listing gave no usable answer",
            extra={
                "action": "wiring_lag_sweep_listing_unavailable",
                "error_class": type(exc).__name__,
            },
        )
        return stats
    stats["live"] = len(forks)

    states = await read_applied_states(get_db_session, [f.reservation_id for f in forks])
    current = now if now is not None else datetime.now(timezone.utc)
    window = redelivery_window_seconds()
    lagging = [f for f in forks if lag_due(f, states.get(f.reservation_id), current, window)]
    stats["lagging"] = len(lagging)
    memory.keep_only({f.reservation_id for f in lagging})

    tick = monotonic()
    ready = []
    for fork in lagging:
        attempt = memory.entry(fork)
        if attempt.not_before > tick:
            stats["waiting"] += 1
        else:
            ready.append((attempt.last_attempt, fork.saved_at, str(fork.reservation_id), fork))
    ready.sort(key=lambda item: item[:3])

    for _last, _saved_at, _key, fork in ready[:LAG_RECONCILES_PER_TICK]:
        await _sweep_one(
            fork,
            states.get(fork.reservation_id),
            get_db_session,
            client,
            reader,
            memory,
            monotonic,
            stats,
        )

    if stats["lagging"] or stats["listing_unavailable"]:
        logger.debug("wiring lag sweep", extra={"action": "wiring_lag_sweep", **stats})
    return stats


async def _sweep_one(fork, state, get_db_session, client, reader, memory, monotonic, stats):
    reservation_id = fork.reservation_id
    if wiring_pass_running(reservation_id):
        stats["busy"] += 1
        return
    attempt = memory.entry(fork)
    async with sweep_slot(get_db_session, reservation_id) as held:
        if not held:
            stats["busy"] += 1
            return
        stats["attempted"] += 1
        attempt.last_attempt = monotonic()
        try:
            outcome = await reconcile_lagging_wiring(
                reservation_id, fork.version, get_db_session, client=client, reader=reader
            )
        except TransientUpstreamError as exc:
            stats["upstream_failed"] += 1
            logger.debug(
                "wiring lag sweep: an upstream gave no answer; retried next tick",
                extra={
                    "action": "wiring_lag_reconcile_deferred",
                    "reservation_id": str(reservation_id),
                    "fork_version": fork.version,
                    "error_class": type(exc).__name__,
                },
            )
            return
        except Exception as exc:
            stats["failed"] += 1
            attempt.failures += 1
            wait = _backoff_seconds(attempt.failures)
            attempt.not_before = attempt.last_attempt + wait
            logger.warning(
                "wiring lag sweep could not reconcile a reservation; its dead-lettered "
                "wiring_changed, if any, stays in the DLQ",
                extra={
                    "action": "wiring_lag_reconcile_failed",
                    "reservation_id": str(reservation_id),
                    "fork_version": fork.version,
                    "error_class": type(exc).__name__,
                    "failures": attempt.failures,
                    "retry_in_seconds": wait,
                },
            )
            return

    if outcome == WIRING_PASS_APPLIED:
        stats["reconciled"] += 1
        memory.attempts.pop(reservation_id, None)
        logger.info(
            "wiring lag sweep reconciled a reservation whose fork version was not applied",
            extra={
                "action": "wiring_lag_reconciled",
                "reservation_id": str(reservation_id),
                "fork_version": fork.version,
                "last_applied": state.last_applied if state is not None else None,
            },
        )
    elif outcome == WIRING_PASS_UNVERIFIED:
        stats["unverified"] += 1
        attempt.failures += 1
        attempt.not_before = attempt.last_attempt + _backoff_seconds(attempt.failures)
    else:
        # Frozen, or a pass that ran since the read stamped the version.
        stats["already_applied"] += 1
        memory.attempts.pop(reservation_id, None)
