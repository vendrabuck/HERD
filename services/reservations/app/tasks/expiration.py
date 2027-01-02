"""Background task that auto-activates and auto-completes reservations."""

import asyncio
import logging
import time
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone

from herd_common.outbox import enqueue_event
from sqlalchemy import Row, and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import AsyncSessionLocal
from app.models.fork_wiring_ledger import ForkWiringLedger
from app.models.outbox import OutboxEvent
from app.models.reservation import (
    WIRING_REFUSAL_PORT_CLAIMED,
    Reservation,
    ReservationDynamicRequest,
    ReservationStatus,
)
from app.services import owed_release
from app.services.fork_instances import forget_instances_told, instances_drawn
from app.services.purpose_service import (
    OWNER_QUOTA_SPENT,
    PROVIDER_ANSWERED_OUTCOMES,
    PURPOSE_CLASSIFY_ROW_OUTCOMES,
    REQUEST_REFUSED,
    classify_purpose_one,
    send_to_back_of_queue,
    settle_refused_requests,
    stamp_purpose_classify_requested,
)
from app.services.reservation_service import (
    DeviceStatusWriteFailed,
    TopologyGone,
    _archive_reservation_fork_best_effort,
    _claim_provision_transition,
    _claim_status_transition,
    _clear_pending_fork_prune,
    _create_reservation_fork_best_effort,
    _fetch_active_forks,
    _fetch_devices_best_effort,
    _heal_non_actionable_prune_marker,
    _lazy_create_reservation_fork,
    _parse_prune_marker_entry,
    _provision_requested_event,
    _prune_marker_actionable,
    _prune_removed_devices_from_fork_best_effort,
    _record_wiring_refusal,
    _release_exclusive_devices_best_effort,
    _reservation_created_event,
    _reservation_failed_event,
    _stamp_pending_prune_attempt,
    clear_fork_membership_refused,
    end_fork_and_release_devices,
    fail_before_its_start,
    is_fork_membership_refused,
    name_live_instance_devices,
    owe_held_devices_shown_available,
    prune_fork_membership_refused,
    release_owed_devices,
    require_stored_topology,
    reserve_devices,
    stage_wiring_changed,
)
from app.services.upstream_failure import UpstreamUnavailable, failure_label, traceback_for

# Terminal reservation statuses whose fork the standing reconciler may archive.
TERMINAL_STATUSES = (
    ReservationStatus.COMPLETED,
    ReservationStatus.CANCELLED,
    ReservationStatus.FAILED,
)

logger = logging.getLogger(__name__)

EXPIRING_SOON_SUBJECT = "herd.reservations.expiring_soon"
COMPLETED_SUBJECT = "herd.reservations.completed"
CREATED_SUBJECT = "herd.reservations.created"
FAILED_SUBJECT = "herd.reservations.failed"
PROVISION_REQUESTED_SUBJECT = "herd.reservations.provision_requested"


async def _run_reminder_cycle() -> None:
    """Stage one reservation.expiring_soon event per reservation in the lead window.

    Selects ACTIVE reservations whose end_time is in the future but within
    `expiry_reminder_lead_seconds` of now and that have not been reminded yet
    (expiry_reminder_sent_at is null). Stamps the timestamp and stages the
    outbox event inside the same transaction (issue #21), so a row is claimed
    and its event durably enqueued atomically; this dedupes the reminder per
    reservation across ticks. A lead window of 0 disables the reminder entirely.

    The relay publishes the staged event; because the stamp and the event commit
    together, a reminded reservation is never reminded again, matching the
    at-most-once intent (a missed publish is impossible now, and a duplicate is
    prevented by the stamp).
    """
    lead = settings.expiry_reminder_lead_seconds
    if lead <= 0:
        return

    now = datetime.now(timezone.utc)
    threshold = now + timedelta(seconds=lead)

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Reservation).where(
                and_(
                    Reservation.status == ReservationStatus.ACTIVE,
                    Reservation.expiry_reminder_sent_at.is_(None),
                    Reservation.end_time > now,
                    Reservation.end_time <= threshold,
                )
            )
        )
        due = result.scalars().all()
        # Stamp the row and stage its event in the same transaction. The
        # eager-loaded devices are still attached here, so the payload is built
        # before the commit.
        for res in due:
            await enqueue_event(
                db,
                OutboxEvent,
                EXPIRING_SOON_SUBJECT,
                {
                    "event": "reservation.expiring_soon",
                    "reservation_id": str(res.id),
                    "user_id": str(res.user_id),
                    "device_ids": [str(d) for d in res.device_ids],
                    "end_time": res.end_time.isoformat(),
                    "purpose_category": res.purpose_category,
                },
            )
            res.expiry_reminder_sent_at = now
            logger.info(
                "Staging expiring_soon reminder for reservation %s",
                res.id,
                extra={
                    "action": "reservation_expiring_soon",
                    "reservation_id": str(res.id),
                },
            )
        await db.commit()


async def _defer_activation(
    reservation_id: uuid.UUID, device_ids: list[uuid.UUID], reason: str
) -> None:
    """Give a claimed reservation back to PENDING, so that a later tick tries again
    (retry-next-tick policy), and release `device_ids`.

    A compare-and-swap (issue #899): a cancel that won meanwhile keeps its CANCELLED and this
    is a no-op write."""
    async with AsyncSessionLocal() as db:
        await _claim_provision_transition(db, reservation_id, ReservationStatus.PENDING)
        await db.commit()
    # PENDING holds nothing (issue #897), so the revert stored that the row's devices are
    # owed, whatever was answered: a same-tick predecessor's release left them alone BECAUSE
    # this row held them as PENDING_PROVISION (issue #898). A claim of the row on a later
    # tick re-flips them.
    await _release_exclusive_devices_best_effort(
        reservation_id,
        device_ids,
        "reservation_activation_revert_failed",
        context_label="failed activation",
    )
    logger.warning(
        "Scheduled activation deferred for %s: %s; retry next tick",
        reservation_id,
        reason,
        extra={
            "action": "scheduled_activation_deferred",
            "reservation_id": str(reservation_id),
        },
    )


async def _its_topology_stays(
    reservation_id: uuid.UUID, topology_id: uuid.UUID, device_ids: list[uuid.UUID]
) -> bool:
    """Whether a claimed reservation may start as far as its topology goes (RES-TOPO-11).

    Its booking asked this too, and a topology that a stored reservation names is not deleted
    (TOPO-DEL-2), so it is gone here only for a booking whose process stopped before it could
    ask, or one from before RES-TOPO-10. Nobody waits for an answer then: the reservation ends
    FAILED with reservation.failed, and its owner is told. While cabling does not say, the
    start waits for a later tick, as it does for inventory.
    """
    try:
        await require_stored_topology(topology_id)
    except TopologyGone:
        async with AsyncSessionLocal() as db:
            res = await db.get(Reservation, reservation_id)
            if res is None or res.status != ReservationStatus.PENDING_PROVISION:
                return False
            failed = await fail_before_its_start(
                db,
                res,
                device_ids,
                "reservation_topology_gone_release_failed",
                tell_owner=True,
                context_label="topology gone",
            )
        if failed:
            logger.warning(
                "Reservation %s not started: its topology was deleted",
                reservation_id,
                extra={
                    "action": "reservation_start_topology_gone",
                    "reservation_id": str(reservation_id),
                    "topology_id": str(topology_id),
                },
            )
        return False
    except UpstreamUnavailable as exc:
        await _defer_activation(reservation_id, device_ids, failure_label(exc))
        return False
    return True


async def _activate_pending_reservation(reservation_id: uuid.UUID) -> bool:
    """Provision and activate one claimed (PENDING_PROVISION) reservation.

    This is the deferred half of create_reservation's immediate path (issue #132):
    a scheduled booking is created PENDING, claimed to PENDING_PROVISION by the
    cycle below at start_time, then handed here to run exactly what a start-now
    reservation runs: flip its exclusive devices to RESERVED in inventory, mark it
    ACTIVE, create the editable fork, and emit reservation.created so execution
    provisions (L1 connect, L2 VLAN) and notifications fire.

    Failure policy is retry-next-tick (decision for #132): if inventory is
    unreachable after retries, the claim is reverted to PENDING and False is
    returned, so a later cycle retries rather than permanently FAILing a valid
    booking. The inventory flip (idempotent re-RESERVED), fork (idempotent on
    reservation_id), and the single reservation.created emit (only after a
    successful flip) make the retry safe.
    """
    async with AsyncSessionLocal() as db:
        res = await db.get(Reservation, reservation_id)
        if res is None or res.status != ReservationStatus.PENDING_PROVISION:
            # Already activated/cancelled or claimed by another instance.
            return False
        device_ids = list(res.device_ids)
        topology_id = res.topology_id
        user_id = res.user_id

    if topology_id is not None and not await _its_topology_stays(
        reservation_id, topology_id, device_ids
    ):
        return False

    # Flip exclusive devices to RESERVED, outside any open transaction. Exclusivity
    # is resolved via the internal-token fetch (same conservative assume-exclusive
    # on fetch failure as the completion path), since the task acts as the system.
    fetch_results = await _fetch_devices_best_effort(device_ids)
    exclusive_ids: list[uuid.UUID] = []
    for did, result in zip(device_ids, fetch_results):
        if isinstance(result, BaseException) or result.get("exclusive", True):
            exclusive_ids.append(did)

    if exclusive_ids:
        try:
            async with AsyncSessionLocal() as db:
                await reserve_devices(db, exclusive_ids)
        except Exception:
            await _defer_activation(reservation_id, exclusive_ids, "inventory flip failed")
            return False

    # Mark ACTIVE and stage reservation.created in the same transaction (issue
    # #21), so the event commits atomically with the ACTIVE row. The payload is
    # built while the row (and its eager-loaded devices) is attached, before the
    # commit.
    async with AsyncSessionLocal() as db:
        res = await db.get(Reservation, reservation_id)
        if res is None or res.status != ReservationStatus.PENDING_PROVISION:
            # A cancel won the flip window (issue #899). It gives the devices their
            # status, and no write of this call can undo that (RES-HOLD-14).
            return False
        if res.dynamic_requests:
            # Gated activation (ADR 0004): a dynamic-carrying reservation stays
            # PENDING_PROVISION with its devices RESERVED; stage
            # provision_requested and let the execution service's callback (or
            # the timeout backstop) own the next transition. The fork and
            # reservation.created follow in the callback path. Publishing after
            # the flip (not at the claim) keeps the retry-next-tick revert
            # above from orphaning instances against a PENDING reservation.
            # Self-transition CAS guard (issue #899): only stage while the row is
            # still PENDING_PROVISION.
            if not await _claim_provision_transition(
                db, reservation_id, ReservationStatus.PENDING_PROVISION
            ):
                return False
            await enqueue_event(
                db, OutboxEvent, PROVISION_REQUESTED_SUBJECT, _provision_requested_event(res)
            )
            await db.commit()
            logger.info(
                "Scheduled dynamic reservation handed to provisioning: %s",
                reservation_id,
                extra={
                    "action": "scheduled_provision_requested",
                    "reservation_id": str(reservation_id),
                },
            )
            return True
        # Compare-and-swap into ACTIVE (issue #899), replacing the db.get re-read
        # whose milliseconds gap a cancel could still land in. The loser stages
        # no event and creates no fork.
        if not await _claim_provision_transition(db, reservation_id, ReservationStatus.ACTIVE):
            return False
        await db.refresh(res)
        await enqueue_event(db, OutboxEvent, CREATED_SUBJECT, _reservation_created_event(res))
        await db.commit()

    # Editable per-reservation fork (best-effort, never raises), mirroring
    # create_reservation's step 8. The reservation.created event is already
    # staged above and the relay will publish it.
    await _create_reservation_fork_best_effort(reservation_id, topology_id, created_by=str(user_id))
    logger.info(
        "Scheduled reservation activated: %s",
        reservation_id,
        extra={"action": "scheduled_activation", "reservation_id": str(reservation_id)},
    )
    return True


async def _complete_expired_rows(
    db: AsyncSession, expired: Sequence[Reservation], now: datetime
) -> list[Reservation]:
    """Auto-complete `expired` ACTIVE rows, staging one reservation.completed each.

    Extracted from _run_expiration_cycle so the ACTIVE-to-COMPLETED
    compare-and-swap can be raced against release_reservation in isolation
    (test_reservation_status_cas_live_pg.py). Returns only the rows THIS call
    completed; the caller commits and releases devices for exactly those. `now`
    is the cycle's clock, the instant the rows were selected against; each
    completion records it as the row's real end (RES-STATUS-4).
    """
    completed: list[Reservation] = []
    for res in expired:
        # Compare-and-swap out of ACTIVE (issue #899): a manual release or a
        # cancel that committed since the SELECT wins the row; skip it, so
        # no second terminal event is staged and its devices are not
        # released twice. Only rows this call completed join `completed`.
        if not await _claim_status_transition(
            db, res.id, (ReservationStatus.ACTIVE,), ReservationStatus.COMPLETED, ended_at=now
        ):
            continue
        completed.append(res)
        # A terminal-transition site (issue #646 phase 2, ADR 0013 point 8;
        # the full list is in stamp_purpose_classify_requested's docstring):
        # marks the row eligible for background purpose classification.
        stamp_purpose_classify_requested(res)
        await enqueue_event(
            db,
            OutboxEvent,
            COMPLETED_SUBJECT,
            {
                "event": "reservation.completed",
                "reservation_id": str(res.id),
                "user_id": str(res.user_id),
                "device_ids": [str(d) for d in res.device_ids],
                "topology_id": str(res.topology_id) if res.topology_id else None,
                "topology_type": res.topology_type.value,
                "purpose_category": res.purpose_category,
            },
        )
        logger.info(
            "Auto-completed reservation %s",
            res.id,
            extra={"action": "auto_complete", "reservation_id": str(res.id)},
        )
    return completed


def _due_pending_stmt(now: datetime):
    """The sweep's claim query: PENDING rows due now, locked FOR UPDATE SKIP LOCKED.

    skip_locked so concurrent service instances do not double-claim, and so a row a
    concurrent cancel holds is skipped rather than waited on; it is a no-op on SQLite
    (unit tests). Split out so the Postgres-live suite can run the REAL query narrowed
    to its own rows on a used database (issue #998).
    """
    return (
        select(Reservation)
        .where(
            and_(
                Reservation.status == ReservationStatus.PENDING,
                Reservation.start_time <= now,
                # A window that already elapsed is never activated (issue
                # #898): it would emit reservation.created, hold ACTIVE for a
                # tick, then complete and release, clobbering a successor's
                # RESERVED. The elapsed rows are failed by the cycle instead.
                Reservation.end_time > now,
            )
        )
        .with_for_update(skip_locked=True)
    )


async def _claim_due_pending_rows(db: AsyncSession, stmt, now: datetime) -> list[uuid.UUID]:
    """Move the rows `stmt` selects from PENDING to PENDING_PROVISION; return their ids.

    The one status write that is not a compare-and-swap (rule RES-STATUS-3): an ORM
    set on rows `stmt` locked FOR UPDATE. It is safe only through that row lock. A
    concurrent cancel that reaches the row first holds it, so SKIP LOCKED leaves it
    out; a cancel that arrives while this transaction holds it blocks, then finds
    PENDING_PROVISION, re-reads, and cancels from there. Pinned against a real
    concurrent cancel by test_sweep_claim_cancel_race_live_pg.py. The caller commits.
    """
    claimed = (await db.execute(stmt)).scalars().all()
    for res in claimed:
        res.status = ReservationStatus.PENDING_PROVISION
        # The provisioning backstops' clock (issue #997): flushed in the same
        # UPDATE as the status, under the same row lock.
        res.provision_started_at = now
        logger.info(
            "Claimed scheduled reservation %s for activation",
            res.id,
            extra={"action": "scheduled_activation_claim", "reservation_id": str(res.id)},
        )
    return [res.id for res in claimed]


async def _run_expiration_cycle() -> None:
    """Single expiration cycle: activate pending, complete expired.

    Auto-completion is the normal end-of-life path for a reservation (most end by
    reaching end_time, not by manual release). For each reservation it completes,
    this stages a reservation.completed event on the same subject and with the
    same payload shape as the manual release path (release_reservation), so the
    execution service deprovisions (L1 disconnect, L2 VLAN teardown) and
    notifications renders the completion. Without it the devices are flipped to
    AVAILABLE in inventory while their config stays wired, letting a new
    reservation be booked on top of stale, never-torn-down config.

    The event is staged in the same transaction that lands the reservation in
    COMPLETED (issue #21), so the event exists iff the completion committed; the
    relay publishes it. The inventory release below is best-effort and runs after
    the commit.
    """
    now = datetime.now(timezone.utc)

    async with AsyncSessionLocal() as db:
        # Claim PENDING reservations whose start_time has passed by moving them to
        # PENDING_PROVISION (the documented PENDING -> PENDING_PROVISION -> ACTIVE
        # path). skip_locked so concurrent service instances do not double-claim;
        # it is a no-op on SQLite (unit tests). Provisioning runs after this
        # transaction commits and the row lock is released, never during HTTP.
        activate_ids = await _claim_due_pending_rows(db, _due_pending_stmt(now), now)

        # Fail PENDING rows whose whole window elapsed before activation (issue
        # #898): a deferred activation (inventory outage) or a long sweep outage.
        # A PENDING row holds nothing in inventory (issue #897), so this makes NO
        # inventory call and NO fork call. Compare-and-swap on PENDING: a cancel
        # that committed since the SELECT wins and this is skipped.
        result = await db.execute(
            select(Reservation)
            .where(
                and_(
                    Reservation.status == ReservationStatus.PENDING,
                    Reservation.end_time <= now,
                )
            )
            .with_for_update(skip_locked=True)
        )
        for res in result.scalars().all():
            if not await _claim_status_transition(
                db, res.id, (ReservationStatus.PENDING,), ReservationStatus.FAILED, ended_at=now
            ):
                continue
            stamp_purpose_classify_requested(res)
            await enqueue_event(db, OutboxEvent, FAILED_SUBJECT, _reservation_failed_event(res))
            logger.warning(
                "Reservation %s: window elapsed before activation; failing it",
                res.id,
                extra={"action": "reservation_window_elapsed", "reservation_id": str(res.id)},
            )

        # Complete ACTIVE reservations whose end_time has passed
        result = await db.execute(
            select(Reservation).where(
                and_(
                    Reservation.status == ReservationStatus.ACTIVE,
                    Reservation.end_time <= now,
                )
            )
        )
        expired = result.scalars().all()
        # Stage the completion event in the same transaction that lands COMPLETED.
        # Mirror the manual release_reservation payload exactly: same subject,
        # event name, and fields, so execution and notifications consumers handle
        # an auto-expiry identically to a manual release. device_ids is the
        # reservation's full set (every device in the topology), not just the
        # exclusive subset released in inventory below. The eager-loaded
        # device_ids is read here while the row is attached, before the commit.
        completed = await _complete_expired_rows(db, expired, now)

        # Timeout backstop (ADR 0004): fail dynamic-carrying reservations stuck
        # in PENDING_PROVISION past provision_timeout_seconds, so a lost
        # provision-result callback never strands a reservation. The clock is
        # provision_started_at, stamped by every transition INTO PENDING_PROVISION
        # (issue #997), not updated_at: other writes do touch a stuck row (a
        # purpose-category PATCH is allowed in every status, and the
        # self-transition CAS guards rewrite the status), and each would restart
        # the timeout. Rows that predate migration 0017 have no stamp and fall
        # back to updated_at. reservation.failed drives execution-side instance
        # teardown. A timeout of 0 disables both backstops rather than instantly
        # reclaiming every in-flight provisioning. Physical-only rows take the
        # revert branch below, not this failing one.
        stuck: list[Reservation] = []
        reverted: list[Reservation] = []
        if settings.provision_timeout_seconds > 0:
            deadline = now - timedelta(seconds=settings.provision_timeout_seconds)
            provision_clock = func.coalesce(
                Reservation.provision_started_at, Reservation.updated_at
            )
            result = await db.execute(
                select(Reservation).where(
                    and_(
                        Reservation.status == ReservationStatus.PENDING_PROVISION,
                        provision_clock <= deadline,
                        exists().where(ReservationDynamicRequest.reservation_id == Reservation.id),
                    )
                )
            )
            candidates = list(result.scalars().all())
            for res in candidates:
                # Compare-and-swap the transition (issue #276). A provision-result
                # callback that committed ACTIVE (or FAILED) between the SELECT
                # above and here wins the row instead, and our conditional UPDATE
                # matches zero rows: skip it, staging no duplicate reservation.failed
                # and, crucially, never tearing down instances the callback just
                # activated. Only rows this call actually failed join `stuck`, so
                # the release loop below never touches a reservation another
                # writer just activated.
                if not await _claim_provision_transition(
                    db, res.id, ReservationStatus.FAILED, ended_at=now
                ):
                    continue
                stuck.append(res)
                # A terminal-transition site (issue #646 phase 2, ADR 0013 point
                # 8; the full list is in stamp_purpose_classify_requested's
                # docstring): marks the row eligible for background purpose
                # classification. The CAS above bypasses the ORM's
                # in-memory status sync, but this column is untouched by it, so
                # setting it here on `res` and committing below is safe.
                stamp_purpose_classify_requested(res)
                await enqueue_event(db, OutboxEvent, FAILED_SUBJECT, _reservation_failed_event(res))
                logger.error(
                    "Provisioning timed out for reservation %s; failing it",
                    res.id,
                    extra={
                        "action": "provision_timeout_failed",
                        "reservation_id": str(res.id),
                    },
                )

            # Restart backstop (issue #318): revert physical-only reservations
            # stranded in PENDING_PROVISION past the same deadline back to PENDING,
            # so a later cycle's claim path re-runs the inventory flip and
            # activation. A physical-only reservation resolves inline (the
            # immediate create path, or the scheduled claim's
            # _activate_pending_reservation), never via a callback, so a process
            # restart between the PENDING_PROVISION commit and that resolving
            # transition otherwise strands the row forever with nothing to reclaim
            # it. Unlike the dynamic backstop this reverts rather than fails: no
            # reservation.created was emitted yet (it commits atomically with the
            # ACTIVE transition), so no execution provisioning ran and there is
            # nothing to tear down; re-activation re-flips the exclusive devices
            # idempotently. PENDING is in the conflict set, so the window stays
            # held across the revert. A PENDING row holds nothing in inventory
            # (issue #897), so every later path (cancel, the elapsed-window
            # failure) assumes there is nothing to release; the devices the
            # stranded attempt set RESERVED are therefore released below, after
            # the commit and only for rows whose revert this call won (issue
            # #993). The NOT EXISTS mirrors the dynamic branch's EXISTS, so the
            # two backstops partition PENDING_PROVISION and never both touch one
            # row.
            result = await db.execute(
                select(Reservation).where(
                    and_(
                        Reservation.status == ReservationStatus.PENDING_PROVISION,
                        provision_clock <= deadline,
                        ~exists().where(ReservationDynamicRequest.reservation_id == Reservation.id),
                    )
                )
            )
            for res in result.scalars().all():
                # Same compare-and-swap discipline (issue #276): an in-process
                # activation that committed ACTIVE (immediate create path or
                # _activate_pending_reservation) between the SELECT above and here
                # wins the row, our conditional UPDATE matches zero rows, and we
                # skip it. The revert only lands when nothing else resolved the
                # row, i.e. the genuine restart-strand case.
                if not await _claim_provision_transition(db, res.id, ReservationStatus.PENDING):
                    continue
                reverted.append(res)
                logger.warning(
                    "Reclaiming stranded physical reservation %s; reverting to PENDING",
                    res.id,
                    extra={
                        "action": "provision_restart_reclaim",
                        "reservation_id": str(res.id),
                    },
                )

        await db.commit()

    # Release the completed reservations' devices BEFORE activating the claimed
    # rows (issue #898), so that a same-tick successor finds the ports its wiring
    # needs given up.
    for res in completed:
        # Holder-aware (issue #898): a successor claimed above (R2.start == R1.end)
        # is PENDING_PROVISION and holds the device, so it is not flipped to AVAILABLE
        # under the successor's activation.
        await end_fork_and_release_devices(
            res.id,
            list(res.device_ids),
            "auto_complete_release_failed",
            context_label="auto-complete",
        )

    # Release the devices of rows the restart backstop reverted to PENDING (issue
    # #993). The revert committed above, so the row now holds nothing; leaving its
    # devices RESERVED would orphan them if the row is then cancelled or its window
    # elapses, since neither path writes inventory for a PENDING row. Holder-aware
    # through the shared release helper: a row claimed above (PENDING_PROVISION) or
    # any other live holder keeps its device. Like the completed release, this runs
    # BEFORE the claimed rows activate. A later claim of the reverted row re-flips
    # its devices.
    for res in reverted:
        await _release_exclusive_devices_best_effort(
            res.id,
            list(res.device_ids),
            "provision_restart_release",
            context_label="restart backstop",
        )

    # Provision each claimed reservation now that the claim is committed and the
    # row lock is released: flip inventory, mark ACTIVE, fork, emit
    # reservation.created (issue #132). Each is independent and best-effort; a
    # deferred one stays PENDING for a later tick.
    for reservation_id in activate_ids:
        await _activate_pending_reservation(reservation_id)

    # Release the timed-out reservations' exclusive devices back to AVAILABLE
    # (the create path's orphaned-RESERVED discipline: FAILED is outside the
    # conflict status set, so a RESERVED device would be unbookable forever).
    for res in stuck:
        # A FAILED reservation's fork is archived too: it records intended wiring even
        # though provisioning never completed.
        await end_fork_and_release_devices(
            res.id, list(res.device_ids), "provision_timeout_release"
        )


# What ends a tick's repeated releases before it has tried every one that is owed, so that
# the steps after it are not held up: no try starts after this many seconds, and none after
# this many that inventory answered with an error. What is left comes first next tick.
OWED_RELEASES_SECONDS = 30.0
OWED_RELEASES_REFUSED = 20


async def _run_owed_release_reconcile() -> None:
    """The one step that puts a device's status in inventory right, in both directions. It
    looks for held devices shown AVAILABLE and stores each as owed (RES-HOLD-15), then tries
    what is owed, releases mostly (issue #2384, RES-HOLD-13): each device once a tick, by
    itself, the one tried longest ago first, until inventory has confirmed its status.

    One device a try, where a transition sends all of its devices at once: inventory takes
    a batch whole or not at all, so one device it refuses would hold back the others. A try
    inventory did not answer ends the step, since the next one would wait for it too.
    """
    async with AsyncSessionLocal() as db:
        try:
            await owe_held_devices_shown_available(db)
        except DeviceStatusWriteFailed as exc:
            if not exc.answered:
                return
    tick = datetime.now(timezone.utc)
    ends = time.monotonic() + OWED_RELEASES_SECONDS
    refused = 0
    while refused < OWED_RELEASES_REFUSED and time.monotonic() < ends:
        async with AsyncSessionLocal() as db:
            debt = await owed_release.take_next(db, tick)
            if debt is None:
                return
            extra = {
                "reservation_id": str(debt.reservation_id),
                "device_id": str(debt.device_id),
            }
            try:
                await release_owed_devices(
                    db,
                    debt.reservation_id,
                    [debt.device_id],
                    context_label="a repeated release",
                )
            except DeviceStatusWriteFailed as exc:
                if not exc.answered:
                    return
                refused += 1
            else:
                logger.info(
                    "Reservation %s: the status of device %s is settled",
                    debt.reservation_id,
                    debt.device_id,
                    extra={"action": "owed_release_settled", **extra},
                )
                continue
        async with AsyncSessionLocal() as db:
            given_up = await owed_release.count_refusal(db, debt)
        if given_up is not None:
            name = given_up.device_name
            logger.error(
                "Reservation %s: giving up the status of device %s (%s) after %d tries "
                "inventory answered with an error. If no reservation has the device and it "
                "still shows RESERVED, set its status by hand",
                debt.reservation_id,
                debt.device_id,
                "no name stored" if name is None else f'"{name}"',
                owed_release.MAX_REFUSALS,
                extra={"action": "owed_release_given_up", **extra, "device_name": name},
            )


# Issue #710: an ACTIVE fork whose reservation_id this DB does not know (cabling
# reports it, but the row is gone or never existed here) is logged and skipped
# forever, never archived, so unguarded it would re-warn at WARNING every tick for
# the life of the process. Process-local, mirroring _fork_backstop_attempts and
# _fork_membership_refused above: pruned against each tick's known-fork-id set so a
# reservation cabling later stops reporting (its fork archives, or the row simply
# leaves the ACTIVE set) does not leak its entry forever.
_unknown_reservation_warned: set[uuid.UUID] = set()

# Issue #1991: the most seconds one tick waits for cabling's active-fork listing.
# The page bound (LIST_WALK_MAX_PAGES) caps the requests, not the time: each request
# has its own 10-second timeouts, so 200 slow pages could hold the sweep for over
# half an hour, and an answer that trickles in keeps one request's read timeout
# from ever firing. A stalled listing delays activation, auto-completion, the
# backstops, the reminders, and the prune by at most these 60 seconds, which equal
# the default tick interval (EXPIRATION_INTERVAL_SECONDS, 60; at a shorter interval
# the same 60 seconds span more ticks). An honest listing (a few pages of an indexed
# query) takes well under a second, and even 200 pages would have 300 milliseconds
# each.
ACTIVE_FORK_LISTING_DEADLINE_SECONDS = 60.0


async def _run_fork_archive_reconcile() -> None:
    """Reconcile ACTIVE forks against reservation state each tick (ADR 0006, ADR 0007).

    Three heals off ONE cabling fetch (ADR 0007 Decision 2: reuse the existing fetch,
    no second round-trip per tick):

    1. Archive (ADR 0006 Decision 5). Cabling keeps a fork ACTIVE until reservations
       archives it on teardown, so a crash between the terminal transition and the
       best-effort archive, or any pre-phase-3 fork, leaves an ACTIVE fork whose
       reservation is over: a zombie that false-contends for cross-reservation port
       claims. Forks whose reservation is terminal (COMPLETED/CANCELLED/FAILED) are
       archived best-effort. The first run archives every pre-phase-3 zombie (the
       one-time backfill, PR #353 notes).
    2. Wiring-staging heal (ADR 0007 Decision 2). A save that committed a new
       fork_version cabling-side but whose reservation.wiring_changed event never
       staged (reservations crashed in the save-then-stage gap) leaves the
       fork_wiring_ledger behind cabling's latest version. For each ACTIVE reservation
       whose cabling latest fork_version strictly exceeds its ledger
       (a missing ledger row counts as 0), a delta-less heal event is staged and the
       ledger advanced, atomically, exactly as the save path does.
    3. Missing-fork backstop (ADR 0009 phase 7). Initial provisioning is fork-driven,
       so an ACTIVE reservation with a parent topology but NO fork in cabling (its
       activation-time fork POST exhausted retries, or the process crashed before it)
       would otherwise stay unwired until the owner happens to open the bench
       (lazy-create). The sweep closes that gap: it fork-creates for exactly those
       reservations via the same idempotent create-then-stage helper activation uses,
       so the initial wiring_changed follows without user action.

    A reservation_id cabling reports that this DB does not know is logged and skipped,
    never touched blind: reservations is the lifecycle authority. The cabling fetch is
    non-fatal to the rest of the sweep: a failure returns early here and the loop also
    guards the call. A listing that has not finished within
    `ACTIVE_FORK_LISTING_DEADLINE_SECONDS` is cancelled and is such a failure (a
    `TimeoutError`; issue #1991), so the sweep's other steps never wait on it longer.
    """
    try:
        async with asyncio.timeout(ACTIVE_FORK_LISTING_DEADLINE_SECONDS):
            forks = await _fetch_active_forks()
    except Exception as exc:
        logger.error(
            "Fork archive reconcile: could not fetch active forks from cabling (%s)",
            failure_label(exc),
            exc_info=traceback_for(exc),
            extra={"action": "fork_reconcile_fetch_failed"},
        )
        return

    reservation_ids = [reservation_id for reservation_id, _ in forks]
    version_by_id = {reservation_id: version for reservation_id, version in forks}

    if reservation_ids:
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(Reservation.id, Reservation.status).where(
                    Reservation.id.in_(reservation_ids)
                )
            )
            status_by_id = {row.id: row.status for row in result}
    else:
        status_by_id = {}

    known_ids = set(reservation_ids)
    for stale_id in _unknown_reservation_warned - known_ids:
        _unknown_reservation_warned.discard(stale_id)

    active_ids: list[uuid.UUID] = []
    for reservation_id in reservation_ids:
        status = status_by_id.get(reservation_id)
        if status is None:
            # Cabling holds an ACTIVE fork for a reservation this service does not
            # know. Do not touch it blind: log it for investigation and skip. Warn
            # once per reservation id per process (issue #710): an unresolved case
            # never goes away on its own, so re-warning every tick forever is pure
            # noise once the first warning has been seen.
            if reservation_id not in _unknown_reservation_warned:
                logger.warning(
                    "Fork archive reconcile: ACTIVE fork for unknown reservation %s; skipping",
                    reservation_id,
                    extra={
                        "action": "fork_reconcile_unknown_reservation",
                        "reservation_id": str(reservation_id),
                    },
                )
                _unknown_reservation_warned.add(reservation_id)
            continue
        if status in TERMINAL_STATUSES:
            await _archive_reservation_fork_best_effort(reservation_id)
            logger.info(
                "Fork archive reconcile: archived fork for terminal reservation %s (%s)",
                reservation_id,
                status.value,
                extra={
                    "action": "fork_reconcile_archived",
                    "reservation_id": str(reservation_id),
                    "reservation_status": status.value,
                },
            )
        elif status == ReservationStatus.ACTIVE:
            active_ids.append(reservation_id)

    await _heal_wiring_staging(active_ids, version_by_id)
    await _backstop_missing_forks(set(version_by_id.keys()))
    await _draw_missing_instances(set(version_by_id.keys()))


# Cap on the IN-clause size for the ledger preload below (issue #710): keeps any
# one query's parameter list bounded regardless of how many ACTIVE forks a tick
# sees, mirroring _PENDING_PRUNE_BATCH's role of bounding per-tick fan-out
# elsewhere in this file.
_LEDGER_PRELOAD_CHUNK = 500


async def _heal_wiring_staging(
    active_ids: list[uuid.UUID], version_by_id: dict[uuid.UUID, int]
) -> None:
    """Stage a heal event for each ACTIVE fork whose version outran its ledger (ADR 0007).

    For each ACTIVE reservation, compares cabling's latest fork_version against the
    fork_wiring_ledger's last_staged_fork_version (a missing row counts as 0). A latest
    strictly greater than the ledger is a missed staging (the save-then-stage crash
    gap, Decision 2): stage a delta-less heal event (released/built None:
    nothing is known of the change it stands for) carrying that version and advance the ledger,
    atomically per reservation, exactly as the save path does. In-sync forks stage
    nothing.

    The "is this fork behind" check (issue #710) is a single column-only preload of
    (reservation_id, last_staged_fork_version) per _LEDGER_PRELOAD_CHUNK ids, rather
    than one db.get(ForkWiringLedger, id) per ACTIVE fork every tick. Only rows that
    turn out to actually need healing then go through stage_wiring_changed's own
    fresh db.get (via _upsert_wiring_ledger): reusing the preloaded, possibly-stale
    entity here would land it in the session identity map and be the row
    _upsert_wiring_ledger mutates, silently widening the read-to-write window between
    "decided to heal" and "advanced the ledger" for every other row read in the same
    preload batch.
    """
    if not active_ids:
        return
    async with AsyncSessionLocal() as db:
        last_staged_by_id: dict[uuid.UUID, int] = {}
        for offset in range(0, len(active_ids), _LEDGER_PRELOAD_CHUNK):
            chunk = active_ids[offset : offset + _LEDGER_PRELOAD_CHUNK]
            result = await db.execute(
                select(
                    ForkWiringLedger.reservation_id,
                    ForkWiringLedger.last_staged_fork_version,
                ).where(ForkWiringLedger.reservation_id.in_(chunk))
            )
            last_staged_by_id.update(dict(result.all()))

        for reservation_id in active_ids:
            cabling_version = version_by_id.get(reservation_id, 0)
            last_staged = last_staged_by_id.get(reservation_id, 0)
            if cabling_version <= last_staged:
                continue
            await stage_wiring_changed(
                db,
                reservation_id,
                cabling_version,
                released=None,
                built=None,
            )
            logger.info(
                "Wiring heal: staged reservation.wiring_changed v%s for reservation %s "
                "(ledger was %s)",
                cabling_version,
                reservation_id,
                last_staged,
                extra={
                    "action": "wiring_heal_staged",
                    "reservation_id": str(reservation_id),
                    "fork_version": cabling_version,
                },
            )


# ADR 0009 phase 7 hardening (issue #448 item 1): a give-up counter for the fork
# backstop below. A reservation whose fork create fails PERMANENTLY (e.g. its parent
# topology was deleted before any fork ever existed) would otherwise re-run the
# 3-attempt retry backoff every tick forever, delaying the same loop that also drives
# activation and completion. This is a per-process in-memory counter, not persisted:
# a process restart resetting it back to zero is acceptable, since the alternative
# (a schema change to persist give-up state for a best-effort backstop) is overkill,
# and a restart-triggered retry of a genuinely stuck reservation costs at most one
# more round of sweep attempts before giving up again.
_FORK_BACKSTOP_MAX_ATTEMPTS = 5
_fork_backstop_attempts: dict[uuid.UUID, int] = {}

# The bound on what the backstop below costs one tick (RES-FORK-14): at most
# _FORK_BACKSTOP_BATCH creates, each ONE try with no backoff, each cancelled after
# _FORK_BACKSTOP_CREATE_DEADLINE_SECONDS. So a hung or failing cabling holds the
# sweep's other steps (activation, auto-complete, the provisioning backstops, the
# pending prune) for at most _FORK_BACKSTOP_BATCH * _FORK_BACKSTOP_CREATE_DEADLINE_SECONDS
# = 50 seconds of cabling waits a tick, whatever the number of rows waiting. The
# deadline is the per-phase timeout activation's create already has.
_FORK_BACKSTOP_BATCH = 5
_FORK_BACKSTOP_CREATE_DEADLINE_SECONDS = 10.0
# The rotation that shares the batch fairly: the tick number at which the backstop
# last asked cabling for each reservation. Per-process and in memory like the
# counter above, pruned with it.
_fork_backstop_last_asked: dict[uuid.UUID, int] = {}
_fork_backstop_tick = 0


async def _backstop_missing_forks(known_fork_ids: set[uuid.UUID]) -> None:
    """Fork-create for ACTIVE reservations cabling has no fork for, when they name a
    topology or hold instances.

    The ADR 0009 phase 7 backstop for the fork-creation-failure case: initial wiring
    is provisioned by the fork's activation-staged reservation.wiring_changed, so a
    reservation whose activation-time fork POST failed (exhausted retries, or a crash
    before the call) has no wiring source at all until its fork exists. Reservations
    with no parent topology and no instance are skipped, exactly as activation skips them
    (ADR 0001 Decision 3 Case A: their fork is lazily created on first edit and starts
    empty, so there is no initial wiring to stage).

    Delegates to _create_reservation_fork_best_effort, so the create is the same
    idempotent cabling POST activation uses and the initial wiring_changed staging
    (ledger-guarded against double-staging a version) follows a success. Best-effort
    per reservation: one failure never blocks the rest, and a later tick retries.

    Bounded per tick (RES-FORK-14): the rows still due (no fork, not given up, not
    refused for good) are ordered never asked first, then least recently asked, then
    by id, and only the first _FORK_BACKSTOP_BATCH are asked this tick, each with ONE
    try and no backoff, cancelled after _FORK_BACKSTOP_CREATE_DEADLINE_SECONDS. Every
    row asked is stamped with the tick before its create, so it rejoins behind every
    due row not asked: while the same K rows stay due, each is asked at least once
    every ceil(K / _FORK_BACKSTOP_BATCH) ticks, and a row cabling keeps refusing or
    failing holds one slot per round, never the batch. The cabling waits of one tick are at most
    _FORK_BACKSTOP_BATCH * _FORK_BACKSTOP_CREATE_DEADLINE_SECONDS seconds.

    Give-up (issue #448 item 1): each reservation whose create here failed (the
    helper returned False: its one try failed, or a 2xx it could not read) increments
    _fork_backstop_attempts; at _FORK_BACKSTOP_MAX_ATTEMPTS a warning
    is logged once and the reservation is skipped on every later tick (no create call,
    no further logging) until either the process restarts or the fork shows up via
    another path (lazy-create, a racing sweep). A reservation that now has a fork
    (present in known_fork_ids, including right after a successful create here) has
    its counter cleared, so a later unrelated failure starts a fresh count.

    Pruning (review follow-up): a reservation that accrues a nonzero counter and then
    leaves this tick's row set entirely (the reservation ends,
    e.g. the user cancels a reservation whose parent topology was deleted, without the
    fork ever succeeding) is otherwise never visited again, so neither pop site above
    fires and its key would leak for the life of the process. Every key not present in
    this tick's row-id set is pruned up front, before the per-row loop, so the counter
    dict never outlives the reservations it tracks. The same prune covers
    _fork_backstop_last_asked and _fork_membership_refused (D3, the 2026-09-04 fork
    endpoint-membership fix).

    D3: a row already marked ``is_fork_membership_refused`` (cabling's prior 409 or
    422 was a final refusal, not a transient failure and not a port claim) is
    skipped with no create call and no give-up counter churn: the refusal will not
    resolve itself on a retry, so this bypasses the bounded-retry give-up machinery
    entirely rather than spending attempts on it. A port claim is never marked
    (RES-FORK-2): the row is asked again at its turn in the rotation while it is
    ACTIVE, and since a refusal returns True it never spends the give-up counter;
    once the other booking lets the port go, the create succeeds and stages the
    initial wiring here. A port-claimed row whose create fails (not a refusal) is
    asked again at its turn too, logged at ERROR each time, and never given up on.
    While the stored refusal is a port claim, the final mark of an earlier refusal (a
    lazy create on read can turn one into a port claim) and the give-up counter are
    both dropped before they are consulted, so the answer's ``retrying`` stays true.

    A row cabling already lists a fork for has its stored wiring refusal cleared
    (RES-FORK-21), when it holds one: the fork may have been made on another path
    (a lazy create on read) after the refusal was recorded. The clear tells the
    owner once, unless another writer cleared it first (RES-FORK-25).

    A row that ends between this select and its create can still get a fork: the
    end's own archive call may run before the fork exists. Such a fork is ACTIVE
    for a terminal reservation, so the next tick's archive step
    (``_run_fork_archive_reconcile``, RES-FORK-12) archives it before this backstop
    runs again, and any port it held is free for that tick's retries; the initial
    wiring_changed staged for it is refused by execution, whose consumer acts on
    the event only for an ACTIVE reservation.
    """
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Reservation).where(
                Reservation.status == ReservationStatus.ACTIVE,
                or_(Reservation.topology_id.is_not(None), Reservation.dynamic_requests.any()),
            )
        )
        rows = result.scalars().all()

    global _fork_backstop_tick
    _fork_backstop_tick += 1
    tick = _fork_backstop_tick

    current_ids = {row.id for row in rows}
    for stale_id in set(_fork_backstop_attempts.keys()) - current_ids:
        _fork_backstop_attempts.pop(stale_id, None)
    for stale_id in set(_fork_backstop_last_asked.keys()) - current_ids:
        _fork_backstop_last_asked.pop(stale_id, None)
    prune_fork_membership_refused(current_ids)

    due: list[Reservation] = []
    for row in rows:
        if row.id in known_fork_ids:
            _fork_backstop_attempts.pop(row.id, None)
            _fork_backstop_last_asked.pop(row.id, None)
            if row.wiring_refusal_record is not None:
                await _record_wiring_refusal(row.id, None)
            continue
        # The reason is read only from an object: a stored value of another shape is no
        # refusal the answer shows, and must not stop the tick for every other row.
        record = row.wiring_refusal_record
        if isinstance(record, dict) and record.get("reason") == WIRING_REFUSAL_PORT_CLAIMED:
            # The user is told this one is retried, so neither bar may stop it.
            _fork_backstop_attempts.pop(row.id, None)
            clear_fork_membership_refused(row.id)
        if is_fork_membership_refused(row.id):
            continue
        if _fork_backstop_attempts.get(row.id, 0) >= _FORK_BACKSTOP_MAX_ATTEMPTS:
            # Already gave up on this reservation; do not re-log or re-attempt.
            continue
        due.append(row)

    # Never asked first, then least recently asked, then by id, so the order is total.
    due.sort(key=lambda row: (_fork_backstop_last_asked.get(row.id, 0), row.id))
    for row in due[:_FORK_BACKSTOP_BATCH]:
        _fork_backstop_last_asked[row.id] = tick
        logger.info(
            "Fork backstop: ACTIVE reservation %s has no fork; creating",
            row.id,
            extra={
                "action": "fork_backstop_create",
                "reservation_id": str(row.id),
            },
        )
        created = await _create_reservation_fork_best_effort(
            row.id,
            row.topology_id,
            created_by=str(row.user_id),
            holds_instances=bool(row.dynamic_requests),
            attempts=1,
            deadline_seconds=_FORK_BACKSTOP_CREATE_DEADLINE_SECONDS,
        )
        if created:
            _fork_backstop_attempts.pop(row.id, None)
            continue

        attempts = _fork_backstop_attempts.get(row.id, 0) + 1
        _fork_backstop_attempts[row.id] = attempts
        if attempts >= _FORK_BACKSTOP_MAX_ATTEMPTS:
            logger.warning(
                "Fork backstop: giving up on reservation %s after %d failed attempts; "
                "will not retry until a process restart or the fork appears via another path",
                row.id,
                attempts,
                extra={
                    "action": "fork_backstop_give_up",
                    "reservation_id": str(row.id),
                    "attempts": attempts,
                },
            )


# The most forks one tick has the missing instances drawn in, and where the next one goes
# on. Each costs two calls with a bound of their own.
_INSTANCE_DRAW_BATCH = 5
_instance_draw_after = uuid.UUID(int=0)


async def _draw_missing_instances(known_fork_ids: set[uuid.UUID]) -> None:
    """Have cabling draw the instances of live reservations whose forks it was not told of
    them for (RES-FORK-29): a fork from before instances were drawn, one made while
    inventory did not answer, and, once each, every fork after a restart of this service.

    In the order of their ids, going on where the tick before stopped, so that one that
    keeps failing holds no other back. The first read of a fork does the same without
    waiting for its turn. Best-effort: a later tick tries again.
    """
    global _instance_draw_after
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Reservation).where(
                Reservation.status == ReservationStatus.ACTIVE,
                Reservation.dynamic_requests.any(),
            )
        )
        rows = result.scalars().all()
    forget_instances_told({row.id for row in rows})
    owed = [row for row in rows if row.id in known_fork_ids and not instances_drawn(row)]
    owed.sort(key=lambda row: (row.id <= _instance_draw_after, row.id))
    for row in owed[:_INSTANCE_DRAW_BATCH]:
        _instance_draw_after = row.id
        try:
            async with asyncio.timeout(_FORK_BACKSTOP_CREATE_DEADLINE_SECONDS):
                await _lazy_create_reservation_fork(row.id, row.topology_id, str(row.user_id))
        except Exception as exc:
            logger.warning(
                "The instances of reservation %s could not be drawn in its topology",
                row.id,
                extra={"action": "fork_instances_not_drawn", "reason": failure_label(exc)},
            )


# Per-tick cap on pending-prune retries, bounding the sweep's cabling fan-out the
# same way the active-fork fetch bounds the other heals. A backlog past the cap is
# picked up on later ticks, in the rotation `_pending_prune_stmt` describes.
_PENDING_PRUNE_BATCH = 20


def _pending_prune_stmt():
    """The pending-prune reconciler's selection: marked rows, least recently taken first.

    `IS NOT NULL` is the whole "something is pending" test, so it holds only because
    the column stores SQL NULL, never a JSON "null", when nothing is pending
    (`none_as_null=True` on the model, migration 0018, and the reconciler's heal of
    any non-actionable marker it still selects; issue #1522). Split out so the tests
    run the REAL statement against rows produced by every write path.

    Order (issue #1528): `pending_fork_prune_attempted_at` ascending with NULLS FIRST
    spelled out (Postgres puts NULLs last on ASC; SQLite, which the unit suites use,
    puts them first, so only the explicit clause makes the two agree), then
    `updated_at`, then `id`, so ties are total. The reconciler stamps every row it takes
    with the tick's time before handling it, so the batch is a rotation: each tick takes
    the head 20 and they rejoin behind every row it did not take. A row that keeps
    failing therefore holds one slot per round, never the batch, and a row never taken
    is ahead of every row already taken. Before #1528 the order was `updated_at` alone,
    which a failing prune never moves, so 20 such rows held every batch.

    Cost: no index serves the filter or the order (none did before #1528 either), so
    the query is one sequential scan of `reservations` and a top-20 sort of the marked
    rows, linear in the table's rows.
    """
    return (
        select(
            Reservation.id,
            Reservation.status,
            Reservation.pending_fork_prune_device_ids,
        )
        .where(Reservation.pending_fork_prune_device_ids.is_not(None))
        .order_by(
            Reservation.pending_fork_prune_attempted_at.asc().nulls_first(),
            Reservation.updated_at,
            Reservation.id,
        )
        .limit(_PENDING_PRUNE_BATCH)
    )


async def _run_pending_prune_reconcile() -> None:
    """Retry pending device-removal fork prunes each tick (issue #462).

    The REMOVE half's standing reconciler, the partner of the archive heal, the
    wiring-staging heal, and the missing-fork backstop: the device-set PATCH records
    removed device ids in pending_fork_prune_device_ids atomically with the edit, so
    a prune that failed its immediate best-effort attempts (cabling outage, 5xx, or a
    crash between the commit and the call) stays durably visible here. Each tick
    retries up to _PENDING_PRUNE_BATCH marked reservations with ONE attempt each (the
    PATCH fast path already ran the backoff; a persistent outage retries next tick,
    the same forever-until-converged posture as the wiring heal). The prune replay is
    idempotent, and success clears exactly what the attempt settled from the marker
    (set-difference under a row lock, so ids a concurrent PATCH unioned in survive).

    An attempt is at what the marker names when it is made, less every device the
    reservation holds then, and carries the number of that device set, which cabling
    refuses once an edit told it a higher one. So a device added again is never pruned
    (RES-FORK-27, issue #2379; `_prune_removed_devices_from_fork`).

    A reservation that went terminal meanwhile drops its marker without a prune:
    terminal teardown releases its wiring from execution's intended ledgers and the
    fork archive settles the port claims, so there is nothing left for a prune to do
    (cabling would answer the ARCHIVED 409 anyway). ACTIVE is the only status that
    writes the marker, so non-ACTIVE here means terminal.

    A selected marker with nothing actionable (not a non-empty list) is healed to SQL
    NULL in any status, under its row lock, before the status branch (issue #1522).

    Every selected row is stamped with this tick's time before anything else is done
    with it (issue #1528), whichever branch follows: the attempt (which then fails,
    raises, or converges), the heal, the terminal clear, or the bad-entry clear. So the
    next tick's batch starts with the rows this one did not take, and a row whose
    attempt raises out of the tick has still moved back. The bound this gives is
    RES-FORK-17's.
    """
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(_pending_prune_stmt())).all()

    attempted_at = datetime.now(timezone.utc)
    for row in rows:
        await _stamp_pending_prune_attempt(row.id, attempted_at)
        pending = row.pending_fork_prune_device_ids
        if not _prune_marker_actionable(pending):
            # Nothing to retry (issue #1522): a JSON "null" or an empty list from a
            # writer older than the fix, or a corrupt non-list value. Healed to SQL
            # NULL so the row leaves the batch; never iterated, so a corrupt value
            # cannot raise and stop the rows after it.
            if await _heal_non_actionable_prune_marker(row.id):
                if pending is None or isinstance(pending, list):
                    logger.warning(
                        "Pending prune reconcile: reservation %s held an empty marker; "
                        "stored SQL NULL",
                        row.id,
                        extra={
                            "action": "pending_prune_empty_marker_healed",
                            "reservation_id": str(row.id),
                        },
                    )
                else:
                    logger.error(
                        "Pending prune reconcile: reservation %s held a corrupt marker "
                        "of type %s; stored SQL NULL",
                        row.id,
                        type(pending).__name__,
                        extra={
                            "action": "pending_prune_corrupt_marker_healed",
                            "reservation_id": str(row.id),
                            "marker_type": type(pending).__name__,
                        },
                    )
            continue
        if row.status != ReservationStatus.ACTIVE:
            await _clear_pending_fork_prune(row.id, pending)
            logger.info(
                "Pending prune reconcile: reservation %s is %s; teardown owns the release",
                row.id,
                row.status.value,
                extra={
                    "action": "pending_prune_terminal_cleared",
                    "reservation_id": str(row.id),
                },
            )
            continue
        device_ids: list[uuid.UUID] = []
        bad_entries: list = []
        for raw in pending:
            parsed = _parse_prune_marker_entry(raw)
            if parsed is None:
                # Defensive: the marker is written from validated UUIDs, so a bad
                # entry is corruption; clear it rather than wedging the reconciler.
                bad_entries.append(raw)
            else:
                # A non-canonical spelling prunes its canonical id, and the clear
                # matches it by that id (issue #1554), so it leaves the batch.
                device_ids.append(parsed)
        if bad_entries:
            await _clear_pending_fork_prune(row.id, bad_entries)
        if not device_ids:
            continue
        logger.info(
            "Pending prune reconcile: retrying fork prune for reservation %s (%d devices)",
            row.id,
            len(device_ids),
            extra={
                "action": "pending_prune_retry",
                "reservation_id": str(row.id),
            },
        )
        await _prune_removed_devices_from_fork_best_effort(row.id, device_ids, attempts=1)


async def _next_to_classify(asked: set[uuid.UUID], over_quota: set[uuid.UUID]) -> Row | None:
    """The id and owner of the row the purpose sweep asks for next, or None: the oldest
    eligible one this tick has not `asked` for, of no owner it has just seen `over_quota`."""
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Reservation.id, Reservation.user_id)
            .where(
                and_(
                    Reservation.purpose_classify_requested_at.is_not(None),
                    Reservation.purpose_suggestion.is_(None),
                    Reservation.purpose_classify_attempts < settings.purpose_classify_max_attempts,
                    Reservation.id.not_in(asked),
                    Reservation.user_id.not_in(over_quota),
                )
            )
            .order_by(Reservation.purpose_classify_requested_at)
            .limit(1)
        )
        return result.one_or_none()


async def _run_purpose_classify_reconcile() -> None:
    """End-of-reservation background purpose classification (issue #646 phase 2,
    ADR 0013 point 8's second pass; issue #706 amendment).

    Each tick takes, one after the other, up to `purpose_classify_batch_size` rows where
    purpose_classify_requested_at is set, purpose_suggestion is still null, and
    purpose_classify_attempts is under the cap, oldest requested first (so a
    backfill of old rows drains before newer terminal reservations queue
    behind it), and classifies each in turn via
    app.services.purpose_service.classify_purpose_one. The attempt cap is
    enforced HERE, in `_next_to_classify`'s SELECT, not inside classify_purpose_one
    itself (issue #808): the admin per-reservation trigger
    (POST /admin/purpose-review/{id}/classify) calls classify_purpose_one
    directly and deliberately bypasses this cap, since it is the operator's
    way to retry one exhausted row without running the global backfill.

    One row never stands in the way of the rows behind it (issue #2648). An
    outcome of PURPOSE_CLASSIFY_ROW_OUTCOMES belongs to the row: it has
    counted an attempt of that row, and the loop goes on, so a row has at most
    purpose_classify_max_attempts of them. OWNER_QUOTA_SPENT belongs to the
    owner: no attempt is counted, the tick asks for no other row of that owner,
    and the refused row takes none of the tick's places, so however many rows an
    owner over the quota has waiting, the others' are reached. REQUEST_REFUSED
    is the row's own only when the provider answered for another row of the
    tick, which is known at its end (settle_refused_requests). Any other outcome
    but "ok" ends the WHOLE tick and counts no attempt, since an outage must not
    burn the attempts of the rows it meets and N more round trips would only
    confirm it. It can be that one row's own at every tick all the same (a model
    endpoint that fails on its prompt), so unless the feature is off, a tick that
    ends before the provider answered for any row sends the row it ended on to the
    back of the queue (send_to_back_of_queue). Every per-row failure is caught inside
    app.services.purpose_service.classify_purpose_one, a 200 whose body is not a
    usable suggestion included (issues #1543 and #1577: one nested past the JSON
    decoder's recursion limit used to raise RecursionError out of it, which ended
    the tick at purpose_classify_loop's catch with no attempt counted, so the same
    oldest row was retried first on every tick and the rows behind it were never
    reached). The catch sits there, not around the call below, because only the
    classifier knows a failure is the row's own and should count an attempt; an
    exception that still reaches this loop (a database error, say) is not per-row
    evidence: it ends the tick at purpose_classify_loop's catch, counts no attempt,
    and the rows after it wait for the next tick.
    """
    asked: set[uuid.UUID] = set()
    over_quota: set[uuid.UUID] = set()
    refused: list[uuid.UUID] = []
    provider_answered = False
    while len(asked) < settings.purpose_classify_batch_size:
        row = await _next_to_classify(asked, over_quota)
        if row is None:
            break
        outcome = await classify_purpose_one(row.id)
        if outcome == OWNER_QUOTA_SPENT:
            over_quota.add(row.user_id)
            continue
        asked.add(row.id)
        if outcome == REQUEST_REFUSED:
            refused.append(row.id)
            continue
        provider_answered = provider_answered or outcome in PROVIDER_ANSWERED_OUTCOMES
        if outcome != "ok" and outcome not in PURPOSE_CLASSIFY_ROW_OUTCOMES:
            # classify_purpose_one already logged the specific reason; this
            # is just the tick-level "stopped here" note.
            logger.info(
                "Purpose classify reconcile: ending this tick early (%s)",
                outcome,
                extra={"action": "purpose_classify_tick_end", "outcome": outcome},
            )
            # Not when the provider answered before it: then the tick got somewhere, and the
            # row is asked first in the next one, as a row that met a rate limit should be.
            if outcome != "feature_off" and not provider_answered:
                await send_to_back_of_queue([row.id])
            break
    await settle_refused_requests(
        refused,
        provider_answered=provider_answered,
        tick_was_full=len(asked) >= settings.purpose_classify_batch_size,
    )


async def expiration_loop(interval_seconds: int = 60) -> None:
    """Run expiration cycles forever at the given interval.

    Each tick runs the state-machine cycle (activate/complete) and then the
    upcoming-expiry reminder cycle. Both cycles stage their NATS events
    (reservation.completed, reservation.created, reservation.expiring_soon) into
    the outbox in the same transaction as the state change (issue #21); the
    outbox relay publishes them, so the loop no longer needs a NATS connection.

    The purpose-classify reconciler used to ride this same loop; issue #702
    moved it to its own task (see purpose_classify_loop below), since it is
    the only reconciler here bound by an LLM call rather than a DB or fast
    HTTP round trip, and a slow or hung orchestrator would otherwise delay
    every reconciler in this loop (activation, auto-completion, both
    provisioning-timeout backstops, fork archiving, wiring heal, and pending
    prune) behind it.
    """
    logger.info("Expiration loop started, interval=%ds", interval_seconds)
    names_after: tuple[uuid.UUID, uuid.UUID] | None = None
    while True:
        try:
            await _run_owed_release_reconcile()
        except Exception as exc:
            logger.error(
                "Owed release cycle failed (%s)", failure_label(exc), exc_info=traceback_for(exc)
            )
        try:
            await _run_expiration_cycle()
        except Exception as exc:
            logger.error(
                "Expiration cycle failed (%s)", failure_label(exc), exc_info=traceback_for(exc)
            )
        try:
            await _run_reminder_cycle()
        except Exception as exc:
            logger.error(
                "Expiry reminder cycle failed (%s)", failure_label(exc), exc_info=traceback_for(exc)
            )
        try:
            await _run_fork_archive_reconcile()
        except Exception as exc:
            logger.error(
                "Fork archive reconcile cycle failed (%s)",
                failure_label(exc),
                exc_info=traceback_for(exc),
            )
        try:
            await _run_pending_prune_reconcile()
        except Exception as exc:
            logger.error(
                "Pending fork-prune reconcile cycle failed (%s)",
                failure_label(exc),
                exc_info=traceback_for(exc),
            )
        try:
            names_after = await name_live_instance_devices(names_after)
        except Exception as exc:
            logger.error(
                "Instance device name cycle failed (%s)",
                failure_label(exc),
                exc_info=traceback_for(exc),
            )
        await asyncio.sleep(interval_seconds)


async def purpose_classify_loop(interval_seconds: int = 60) -> None:
    """Run the end-of-reservation purpose-classification reconciler forever,
    at its OWN interval, independent of expiration_loop (issue #702).

    _run_purpose_classify_reconcile awaits one orchestrator LLM call per
    eligible row, serially, each bounded by purpose_classify_timeout_seconds
    (default 30s) and up to purpose_classify_batch_size (default 20) rows per
    tick: worst case a single tick can run for minutes. expiration_loop's
    other reconcilers are all DB- or fast-HTTP-bound; coupling this one to
    the same fixed-delay loop meant a slow or hung orchestrator delayed
    scheduled activation, auto-completion, both provisioning-timeout
    backstops, fork archiving, wiring heal, and pending prune behind it. This
    loop's body stays sequential (never `asyncio.gather`'d): the batch is one
    provider account fanning out to inventory and cabling per call, and
    running them concurrently would multiply that fan-out for no benefit.
    """
    logger.info("Purpose classify loop started, interval=%ds", interval_seconds)
    while True:
        try:
            await _run_purpose_classify_reconcile()
        except Exception as exc:
            logger.error(
                "Purpose classify reconcile cycle failed (%s)",
                failure_label(exc),
                exc_info=traceback_for(exc),
            )
        await asyncio.sleep(interval_seconds)
