"""Background loop that fires due device-config apply jobs.

The scheduler polls `device_config_apply_jobs` every
`settings.apply_scheduler_interval_seconds` for rows where
`status='pending' AND scheduled_for <= now()`. Each due job is claimed by
flipping its status to `running`, then resolved in one of these ways:

- `success` if the execution service returns 2xx with a SUCCESS run.
- `skipped` if the job had a `reservation_id` and the reservations service
  reports the reservation is not currently active, OR (issue #704) the
  creator's account is not active, or the creator does not pass the authority
  check schedule_apply_job required (explicit `manage` ACL, or reservation-owner
  of an active reservation containing the device), re-evaluated at fire time with
  no user JWT via herd_common.acl's internal-token variants.
- `failed` for any other known outcome (never sent, refused, malformed payload).
- back to `pending`, to be tried at a later tick, when one of the two checks above
  could not be answered (issue #2254): a service that decides it was unreachable or
  gave no usable answer. This claim sent nothing. A job still without an answer at a
  try `settings.apply_job_check_retry_seconds` or more after the first such try ends
  `skipped`, with a reason that says the check could not be made.
- back to `pending` as well, for as long as it takes, when execution answered that it did
  not start the run (issues #2296, #2301): the device was busy with another configure, or
  the send came too late.

A job whose run may still be going, or may have ended unheard, stays `running` (issue
#2296). Each tick asks execution how such runs ended (`_settle_sent_jobs`).

The applies of one device are claimed in the order they were due (`_in_turn`): a job
waits while one due before it is not finished. A dry run changes no device and has no
turn to keep.

The loop authenticates to execution via INTERNAL_API_TOKEN at
`/execute/internal`; the reservations, auth, and ACL checks use the same token
where needed. The pipeline never raises out of the loop, so a single bad
job cannot stall the others.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Collection
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

import httpx
from herd_common.acl import (
    AuthorityNotKnown,
    user_has_manage_or_owns_active_reservation_internal,
)
from herd_common.configure_runs import configure_run_bound_seconds
from herd_common.device_config import connection_type_supports_configure
from herd_common.upstream_body import WRONG_FIELD, UpstreamBodyUnusable, read_json_body
from sqlalchemy import and_, case, exists, func, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.config import settings
from app.models.device import Device
from app.models.device_config_apply_job import DeviceConfigApplyJob
from app.models.device_config_version import DeviceConfigVersion
from app.services.apply_outcome import (
    NOT_SENT_ERRORS,
    OUTCOME_NOT_KNOWN_ERROR,
    STORED_CONFIG_TOO_DEEP_DETAIL,
    execute_timeout,
    judge_success_answer,
    move_current_config_pointer,
    not_started,
    refusal_error,
    stored_config_too_deep,
    unreachable_error,
)
from app.services.db_refusal import read_committed
from app.services.published_schema import driver_for_device

logger = logging.getLogger(__name__)

# Pinned (issues #839/#840): tests match on this exact string. Fired when a
# job's device driver can no longer (or never could) configure at fire time,
# e.g. a job queued before the schedule-time gate existed, or a driver swap
# between scheduling and firing.
DRIVER_CANNOT_CONFIGURE_ERROR = (
    "driver cannot configure: the device's driver contract has no configure method"
)

# Pinned: tests match on these exact strings. Each `skipped` reason says one thing that
# was established: the first of each pair, that the services answered no; the second
# (issue #2254), that they did not answer for as long as the job was kept.
RESERVATION_INACTIVE_ERROR = "reservation not currently active"
RESERVATION_UNCHECKED_ERROR = "could not check in time whether the reservation is active"
CREATOR_UNAUTHORIZED_ERROR = "creator no longer authorized for this device"
CREATOR_UNCHECKED_ERROR = (
    "could not check in time whether the creator is authorized for this device"
)


class _ReservationNotKnown(Exception):
    """Neither active nor inactive: the reservations service did not answer."""


def _utc_now() -> datetime:
    """The scheduler's one clock."""
    return datetime.now(timezone.utc)


_Earlier = aliased(DeviceConfigApplyJob)

# How an apply due earlier is still ahead of a later one of its device. For a claim, as
# long as it is not finished. The listing leaves out a job behind one that is running or
# waits for an answer, which would only take a place of the tick. It keeps a job behind
# one not tried yet, after every job whose turn has come: when the tick has a place for
# both, it fires the second after the first if that one finishes, and else the claim
# refuses the second.
_NOT_FINISHED = _Earlier.status.in_(("pending", "running"))
_RUNNING_OR_WAITING = or_(
    _Earlier.status == "running",
    and_(_Earlier.status == "pending", _Earlier.check_unanswered_at.is_not(None)),
)


def _in_turn(ahead):
    """The job may go: it is a dry run, or no apply of its device due before it is still
    `ahead` (issue #2254, CFG-SCHED-2).

    So the configurations of one device are sent in the order they were due (CFG-SCHED-2
    names what this cannot order). Two jobs due at the same instant go by id, the tie
    rule of the job list (CFG-JOB-8). A dry run sends nothing to the device
    (docs/DRIVERS.md, "Dry-run support"), so it neither waits nor is waited for. That
    order is total, so the first unfinished apply of a device never waits for another. A
    finished job never becomes unfinished again, so a claim that finds none ahead stays
    right for every job recorded by then.
    """
    return or_(
        DeviceConfigApplyJob.dry_run.is_(True),
        ~exists().where(
            _Earlier.device_id == DeviceConfigApplyJob.device_id,
            _Earlier.dry_run.is_(False),
            tuple_(_Earlier.scheduled_for, _Earlier.id)
            < tuple_(DeviceConfigApplyJob.scheduled_for, DeviceConfigApplyJob.id),
            ahead,
        ),
    )


async def _due_jobs(db: AsyncSession, now: datetime, limit: int = 10) -> list[DeviceConfigApplyJob]:
    """Fetch due pending jobs, locking them against concurrent schedulers.

    Uses SELECT ... FOR UPDATE SKIP LOCKED on Postgres so two inventory replicas
    cannot pull the same row in the same tick. SQLite (test backend) silently
    ignores FOR UPDATE; tests cover the lost-race path via the conditional
    UPDATE in `fire_job` instead.

    The locks last only as long as the listing's transaction: the loop lists in a
    session of its own (`_list_due_job_ids`) that ends before any job is claimed,
    and each job is then fired in a session of its own (`_fire_jobs`). The
    conditional UPDATE in `fire_job`'s claim step closes the resulting window.

    Jobs whose turn has come (`_in_turn`) come first: those never put back, oldest
    `scheduled_for` first, then those put back because a check could not be answered, the
    one tried longest ago first (issue #2254). So jobs that wait for an answer take only
    the places the others leave, and take turns for them: each comes round as places are
    left. After all of these come the jobs behind an earlier apply of their device that is
    not tried yet. The claim refuses such a job unless that one finishes in the same tick,
    so it takes no place from a job whose turn has come, and it comes round when those
    ahead of it are finished. A job behind an earlier apply of its device that is running
    or waits for an answer is left out.
    """
    rows = await db.execute(
        select(DeviceConfigApplyJob)
        .where(
            DeviceConfigApplyJob.status == "pending",
            DeviceConfigApplyJob.scheduled_for <= now,
            _in_turn(_RUNNING_OR_WAITING),
        )
        .order_by(
            case((_in_turn(_NOT_FINISHED), 0), else_=1),
            DeviceConfigApplyJob.check_unanswered_at.asc().nulls_first(),
            DeviceConfigApplyJob.scheduled_for.asc(),
            DeviceConfigApplyJob.id.asc(),
        )
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    return list(rows.scalars().all())


async def _reservation_active(client: httpx.AsyncClient, reservation_id: uuid.UUID) -> bool:
    """Check whether a reservation is currently active.

    Calls the reservations service `/internal/{id}` endpoint with X-Internal-Token.
    The server returns a precomputed `is_active` boolean that combines status with
    the time window, so this caller does not duplicate that logic. False is an answer:
    `is_active` false, or a 404 (no such reservation), the same reading as at schedule
    time (CFG-JOB-4). Any failure raises `_ReservationNotKnown` (issue #2254): it never
    fires the job, and it is not a "not active" either.
    """
    if not settings.internal_api_token:
        logger.warning("apply scheduler: no internal token configured to read a reservation")
        raise _ReservationNotKnown
    url = f"{settings.reservations_service_url.rstrip('/')}/internal/{reservation_id}"
    headers = {"X-Internal-Token": settings.internal_api_token}
    try:
        resp = await client.get(url, headers=headers, timeout=5.0)
    except httpx.HTTPError as exc:
        _log_unread_reservation(reservation_id, type(exc).__name__)
        raise _ReservationNotKnown from None
    if resp.status_code == 404:
        return False
    if resp.status_code != 200:
        _log_unread_reservation(reservation_id, f"status {resp.status_code}")
        raise _ReservationNotKnown
    try:
        is_active = read_json_body(resp, expect=dict).get("is_active")
        if not isinstance(is_active, bool):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except UpstreamBodyUnusable as exc:
        # Unusable, so not known like any failure (issues #1096, #2032).
        _log_unread_reservation(reservation_id, f"unusable body: {exc.reason}")
        raise _ReservationNotKnown from None
    return is_active


def _log_unread_reservation(reservation_id: uuid.UUID, why: str) -> None:
    """`why` is HERD's own text: an exception class, a status code, or a fixed reason."""
    logger.warning(
        "apply scheduler: could not read whether reservation %s is active (%s)",
        reservation_id,
        why,
    )


async def _creator_still_authorized(job: DeviceConfigApplyJob) -> bool:
    """Re-check the job creator's authority at fire time (issue #704).

    Schedule time and fire time can be far apart (the horizon is up to
    apply_job_max_horizon_days), and nothing revokes a queued job when its
    creator's manage grant is removed or their reservation on the device
    ends. This re-evaluates the same two grounds schedule_apply_job accepted
    (explicit `manage` ACL, or reservation-owner-of-an-active-reservation-
    containing-the-device), using the internal-token variants since the
    scheduler has no user JWT to forward for job.created_by. Runs
    unconditionally, independent of whether the job also carries a
    reservation_id: the reservation_id branch below only re-verifies THAT
    reservation is still active, it says nothing about whether the creator
    still has ANY standing to apply configs to this device at all (e.g. a
    manage grant that never involved a reservation).

    Auth is asked first whether the creator's account is active. False when it is
    not, or when acl and reservations both answered no; raises AuthorityNotKnown
    when the services did not settle it (issue #2254).
    """
    return await user_has_manage_or_owns_active_reservation_internal(
        user_id=job.created_by,
        device_id=job.device_id,
        auth_service_url=settings.auth_service_url,
        acl_service_url=settings.acl_service_url,
        reservations_service_url=settings.reservations_service_url,
        internal_api_token=settings.internal_api_token,
    )


# What a send is, beside a job's `success` and `failed`: the run may still be going, or
# may have ended unheard; or execution did not start it.
_STILL_OUT = "still out"
_NOT_STARTED = "not started"


class _Sent(NamedTuple):
    status: str
    run_id: uuid.UUID | None
    error: str | None
    started_at: datetime | None = None


class _RunNotKnown(Exception):
    """Execution gave no usable answer about a run."""


class _ExecutionNotReached(_RunNotKnown):
    """Execution gave no answer at all, so asking about another run is of no use now."""


# A claim may start its run this long and no longer. Execution refuses a later send
# (CFG-EXEC-23), so once a claim is stale nothing it sent can still start, however long
# its scheduler was paused (issue #2301).
START_WITHIN_SECONDS = 60

# Allowed between the clocks of inventory and execution.
CLOCK_ALLOWANCE_SECONDS = 30


def stale_running_after() -> int:
    """The age, in seconds, past which a claim is stale: its run, if one was started, has
    ended or never will (CFG-STATE-5)."""
    return (
        START_WITHIN_SECONDS
        + configure_run_bound_seconds(settings.execution_timeout_seconds)
        + CLOCK_ALLOWANCE_SECONDS
    )


def _run_id(job_id: uuid.UUID, claimed_at: datetime) -> uuid.UUID:
    """The id of the one run this claim of the job may start, chosen here so that the run
    can be asked for when its answer is lost."""
    return uuid.uuid5(job_id, _as_utc(claimed_at).astimezone(timezone.utc).isoformat())


async def _read_run(client: httpx.AsyncClient, run_id: uuid.UUID) -> _Sent | None:
    """How a run ended, `_STILL_OUT` while it has not, or None when execution has no such
    run. Raises `_RunNotKnown` when execution did not say."""
    url = f"{settings.execution_service_url.rstrip('/')}/runs/{run_id}/internal"
    headers = {"X-Internal-Token": settings.internal_api_token}
    try:
        resp = await client.get(url, headers=headers, timeout=5.0)
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise _RunNotKnown(f"status {resp.status_code}")
        status = read_json_body(resp, expect=dict).get("status")
        if not isinstance(status, str):
            raise _RunNotKnown(WRONG_FIELD)
    except httpx.HTTPError as exc:
        raise _ExecutionNotReached(type(exc).__name__) from None
    except UpstreamBodyUnusable as exc:
        raise _RunNotKnown(exc.reason) from None
    if status in ("PENDING", "RUNNING"):
        return _Sent(_STILL_OUT, run_id, None)
    return _judged(resp)


def _judged(resp) -> _Sent:
    # One success rule for both apply paths (issue #1094, apply_outcome): a 2xx
    # is a success only with a JSON object whose run status is SUCCESS; a missing
    # status is never a success (issue #720).
    outcome = judge_success_answer(resp)
    return _Sent(outcome.job_status, outcome.run_id, outcome.error, outcome.started_at)


async def _post_internal_execute(
    client: httpx.AsyncClient,
    job: DeviceConfigApplyJob,
    config: dict,
) -> _Sent:
    """POST to /execute/internal and say what came of it."""
    url = f"{settings.execution_service_url.rstrip('/')}/execute/internal"
    claimed_at = _as_utc(job.claimed_at or _utc_now())
    run_id = _run_id(job.id, claimed_at)
    headers = {"X-Internal-Token": settings.internal_api_token}
    body = {
        "device_id": str(job.device_id),
        "action": "configure",
        "user_id": str(job.created_by),
        "method_kwargs": config,
        "dry_run": bool(job.dry_run),
        # The run is tagged with the job's reservation (issue #1090), so the
        # reservation owner can read its transcript and find it in the
        # reservation's run list; null for a job tied to no reservation.
        "reservation_id": str(job.reservation_id) if job.reservation_id else None,
        # The version the configuration came from: execution stores the run's
        # arguments masked and reads them back from this version on a retry.
        "config_version_id": str(job.version_id),
        "run_id": str(run_id),
        "start_by": (claimed_at + timedelta(seconds=START_WITHIN_SECONDS)).isoformat(),
    }
    try:
        resp = await client.post(url, json=body, headers=headers, timeout=execute_timeout())
    except NOT_SENT_ERRORS as exc:
        return _Sent("failed", None, unreachable_error(exc))
    except httpx.HTTPError as exc:
        unreachable_error(exc)
        return _Sent(_STILL_OUT, run_id, None)
    if not_started(resp):
        return _Sent(_NOT_STARTED, None, refusal_error(resp))
    if resp.status_code >= 500:
        # An answer of execution's own failure says nothing about the run: ask for it.
        try:
            run = await _read_run(client, run_id)
        except _RunNotKnown:
            return _Sent(_STILL_OUT, run_id, None)
        if run is not None:
            return run
    if resp.status_code >= 400:
        # The job row's error is HERD-authored text only (issue #1093), the
        # same text the immediate apply returns.
        return _Sent("failed", None, refusal_error(resp))
    return _judged(resp)


async def _resweep_stale_running(
    db: AsyncSession,
    now: datetime,
    stale_after_seconds: int | None = None,
    keep: Collection[uuid.UUID] = (),
) -> int:
    """Re-queue jobs left in `running` past the stale threshold.

    A stuck-running job has status='running', fired_at=NULL (terminal flip never
    happened), and was CLAIMED more than the threshold ago (issue #1089). The age
    is measured from `claimed_at`, which the claim in `fire_job` writes, never
    from `scheduled_for`: a job claimed late (after a scheduler outage, behind a
    backlog, or created with a time already in the past) is legitimately being
    fired long after its scheduled time, and re-queuing it would let a second
    scheduler fire it again. Past the threshold (`stale_running_after`) the run of the
    claim has ended or never started (issue #2301), and `keep` names the jobs whose run
    execution knows or could not be asked about (`_settle_sent_jobs`): those stay. So a
    job re-queued here was never run. A row claimed before
    `claimed_at` existed has it null and falls back to `scheduled_for`, the old
    rule. The re-queue clears `claimed_at` so the next claim restarts the clock.

    Returns the row count that was re-queued (useful for tests + logs).
    """
    if stale_after_seconds is None:
        stale_after_seconds = stale_running_after()
    threshold = now - timedelta(seconds=stale_after_seconds)
    result = await db.execute(
        update(DeviceConfigApplyJob)
        .where(
            DeviceConfigApplyJob.status == "running",
            DeviceConfigApplyJob.fired_at.is_(None),
            func.coalesce(DeviceConfigApplyJob.claimed_at, DeviceConfigApplyJob.scheduled_for)
            < threshold,
            DeviceConfigApplyJob.id.not_in(keep),
        )
        .values(status="pending", claimed_at=None)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    if result.rowcount:
        logger.warning("resweep: re-queued %d stale-running apply job(s)", result.rowcount)
    return result.rowcount or 0


def _held_by_this_claim(job_id: uuid.UUID, claimed_at: datetime):
    """The guard of the crash write (issue #1834): the job is still `running` and
    still carries the `claimed_at` this claim wrote. A job the stale sweep re-queued
    (which clears `claimed_at`), or that another scheduler claimed since (which
    writes its own), is no longer this claim's to write."""
    return (
        DeviceConfigApplyJob.id == job_id,
        DeviceConfigApplyJob.status == "running",
        DeviceConfigApplyJob.claimed_at == claimed_at,
    )


def _finishable_by_this_claim(job_id: uuid.UUID, claimed_at: datetime):
    """The guard of a terminal write (issue #1834): the job has no outcome yet
    (`fired_at` null) and is either still `running` under the `claimed_at` this
    claim wrote, or `pending` with no claim. The second is a job the stale sweep
    re-queued (it writes `status = 'pending'` and clears `claimed_at`, and only
    touches a row whose `fired_at` is null) while this claim's fire was still out
    and that no claim holds: nobody has claimed it since, or a claim that did put it
    back without sending anything (`_put_back`). This claim's outcome is the only one
    there is, so it is stored, and the next tick finds nothing to fire again. A job
    another scheduler claimed since is `running` under that claim's `claimed_at`,
    and that claim owns its record."""
    return (
        DeviceConfigApplyJob.id == job_id,
        DeviceConfigApplyJob.fired_at.is_(None),
        or_(
            and_(
                DeviceConfigApplyJob.status == "running",
                DeviceConfigApplyJob.claimed_at == claimed_at,
            ),
            and_(
                DeviceConfigApplyJob.status == "pending",
                DeviceConfigApplyJob.claimed_at.is_(None),
            ),
        ),
    )


async def _mark_failed_in_fresh_session(
    session_factory: async_sessionmaker[AsyncSession],
    job_id: uuid.UUID,
    claimed_at: datetime,
    error: str,
) -> bool:
    """Record a crash of `fire_job` as `failed`, from a fresh session, for a job
    this scheduler claimed and has not finished (issue #1834).

    The write is a compare-and-swap on `status = 'running'` and on the
    `claimed_at` the claim wrote, so it changes only a job this scheduler holds:
    a job whose claim raised stays as it is (`pending` is tried at the next tick;
    `cancelled`, `success`, `failed`, and `skipped` are never changed), and a job
    whose terminal write was already stored keeps that outcome. Returns whether a
    row was written. Swallows secondary errors: this is best-effort cleanup, and a
    job left `running` is re-queued by the stale sweep.
    """
    try:
        async with session_factory() as fresh:
            result = await fresh.execute(
                update(DeviceConfigApplyJob)
                .where(*_held_by_this_claim(job_id, claimed_at))
                .values(
                    status="failed",
                    error=error,
                    fired_at=_utc_now(),
                )
                .execution_options(synchronize_session=False)
            )
            await fresh.commit()
    except Exception:
        logger.exception("could not record fire_job crash for job %s", job_id)
        return False
    if not result.rowcount:
        logger.info("apply job %s is not running under this claim; crash not recorded", job_id)
        return False
    return True


async def _finish(
    db: AsyncSession,
    job_id: uuid.UUID,
    claimed_at: datetime,
    status: str,
    error: str | None,
    run_id: uuid.UUID | None = None,
) -> bool:
    """Write a claimed job's terminal status, `error`, `run_id`, and `fired_at`
    together, as a compare-and-swap on this claim (`_finishable_by_this_claim`):
    the job is still `running` under this claim, or it is back in the queue with no
    outcome and no claim. Does not commit. Returns False, writing
    nothing, when another claim holds the job or it already has an outcome."""
    result = await db.execute(
        update(DeviceConfigApplyJob)
        .where(*_finishable_by_this_claim(job_id, claimed_at))
        .values(
            status=status,
            error=error,
            run_id=run_id,
            fired_at=_utc_now(),
        )
        .execution_options(synchronize_session=False)
    )
    if not result.rowcount:
        logger.warning(
            "apply job %s is held by another claim or already finished; outcome %s not recorded",
            job_id,
            status,
        )
        return False
    return True


def _as_utc(value: datetime) -> datetime:
    """SQLite (the test backend) drops the zone; Postgres keeps it."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


async def _put_back(
    db: AsyncSession,
    job: DeviceConfigApplyJob,
    claimed_at: datetime,
    unchecked_error: str,
) -> None:
    """Return a claimed job to the queue because a check could not be answered, or end
    it when it has been kept long enough (issue #2254, CFG-SCHED-11).

    Called only before this claim sent anything to execution. The wait is measured
    between claims, from the first one whose check was not answered
    (`check_unanswered_since`), not from `scheduled_for`: a job claimed late, after an
    outage of the scheduler itself or behind an earlier apply of its device, still gets
    its whole wait. Putting it back is a compare-and-swap on this claim, like the crash
    write; a job this claim no longer holds is left as it is.
    """
    since = _as_utc(job.check_unanswered_since or claimed_at)
    kept = settings.apply_job_check_retry_seconds
    if claimed_at - since >= timedelta(seconds=kept):
        logger.warning(
            "apply job %s: a fire-time check was not answered within %d seconds; skipped (%s)",
            job.id,
            kept,
            unchecked_error,
            extra={"action": "apply_job_check_gave_up", "job_id": str(job.id)},
        )
        await _finish(db, job.id, claimed_at, "skipped", unchecked_error)
        await db.commit()
        return
    result = await db.execute(
        update(DeviceConfigApplyJob)
        .where(*_held_by_this_claim(job.id, claimed_at))
        .values(
            status="pending",
            claimed_at=None,
            check_unanswered_since=since,
            check_unanswered_at=claimed_at,
        )
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    if not result.rowcount:
        logger.info("apply job %s is not running under this claim; not put back", job.id)
        return
    logger.warning(
        "apply job %s: a fire-time check could not be answered; it stays scheduled and is "
        "tried again",
        job.id,
        extra={"action": "apply_job_check_unanswered", "job_id": str(job.id)},
    )


async def _requeue_not_started(
    db: AsyncSession, job_id: uuid.UUID, claimed_at: datetime, why: str | None
) -> None:
    """Return a job execution did not start to the queue, if this claim still holds it."""
    await db.execute(
        update(DeviceConfigApplyJob)
        .where(*_held_by_this_claim(job_id, claimed_at))
        .values(status="pending", claimed_at=None)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    logger.warning("apply job %s was not started and is tried again (%s)", job_id, why)


async def _record_outcome(
    db: AsyncSession, job: DeviceConfigApplyJob, claimed_at: datetime, sent: _Sent
) -> None:
    """Store how the run of this claim ended, with the records that go with it."""
    if not await _finish(db, job.id, claimed_at, sent.status, sent.error, sent.run_id):
        # Another scheduler claimed the job after the stale sweep re-queued it:
        # its outcome, and the records that go with it, are left to that claim.
        await db.commit()
        return
    if sent.status == "success":
        version = await db.get(DeviceConfigVersion, job.version_id)
        if version is not None and sent.run_id is not None:
            version.last_apply_run_id = sent.run_id
        # The device now has this version applied (issue #1094), the same record
        # an immediate apply writes. A dry run pushed nothing, so it leaves the
        # pointer where it was.
        if not job.dry_run:
            await move_current_config_pointer(db, job.device_id, job.version_id, sent.started_at)
    await db.commit()


async def fire_job(
    db: AsyncSession,
    job: DeviceConfigApplyJob,
    client: httpx.AsyncClient,
    *,
    claimed_at: datetime | None = None,
) -> None:
    """Drive a single due job through to terminal state, or put it back in the queue
    when one of its two checks could not be answered (`_put_back`, issue #2254) or
    execution did not start its run. A job whose run may still be going stays `running`
    (issue #2296).

    The claim step is a conditional UPDATE: only flip to `running` if the row
    is still `pending` and its turn has come (`_in_turn`). If another replica raced
    us and won the lock, or an earlier apply of the device is not finished, the
    UPDATE affects 0 rows and we return without firing; a job that waits its turn
    keeps its row as it is. This is the canonical optimistic-concurrency claim; the
    claim, not the FOR UPDATE SKIP LOCKED in `_due_jobs`, is what keeps two schedulers
    off one job, and the applies of one device in order: an earlier one may have been
    put back, or claimed by another scheduler, since the listing.

    The claim writes `claimed_at` (the caller's value, so the crash path in
    `_fire_jobs` can name the claim it made; now when none is given), and every
    later write of the job is a compare-and-swap on that value: the terminal
    write (`_finish`) on `running` under it, or on a re-queue nobody has claimed
    since; the put-back and the crash write on `running` under it alone. So this claim never
    overwrites a job another claim holds or one that already has an outcome.
    """
    job_id = job.id
    claimed_at = claimed_at or _utc_now()
    claim = await db.execute(
        update(DeviceConfigApplyJob)
        .where(
            DeviceConfigApplyJob.id == job_id,
            DeviceConfigApplyJob.status == "pending",
            _in_turn(_NOT_FINISHED),
        )
        .values(status="running", claimed_at=claimed_at)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    if claim.rowcount == 0:
        logger.info(
            "apply job %s not claimed: it is no longer pending, or an earlier apply of its "
            "device is not finished",
            job_id,
        )
        return
    # Read back: a job goes with its device (ON DELETE CASCADE), and another request
    # may have deleted the device since the claim's commit (issue #1829). There is
    # then nothing to fire and no row to write an outcome to.
    stored = await read_committed(db, DeviceConfigApplyJob, job_id)
    if stored is None:
        logger.info("apply job %s was deleted after its claim; skipping", job_id)
        return
    job = stored

    if job.reservation_id is not None:
        try:
            active = await _reservation_active(client, job.reservation_id)
        except _ReservationNotKnown:
            await _put_back(db, job, claimed_at, RESERVATION_UNCHECKED_ERROR)
            return
        if not active:
            await _finish(db, job_id, claimed_at, "skipped", RESERVATION_INACTIVE_ERROR)
            await db.commit()
            return

    # Fire-time authority re-check (issue #704), run regardless of whether
    # reservation_id is set: schedule-time authorization is stale by the
    # time a deferred job fires, and the reservation_id branch above only
    # re-verifies that specific reservation, not the creator's standing.
    try:
        authorized = await _creator_still_authorized(job)
    except AuthorityNotKnown:
        await _put_back(db, job, claimed_at, CREATOR_UNCHECKED_ERROR)
        return
    if not authorized:
        await _finish(db, job_id, claimed_at, "skipped", CREATOR_UNAUTHORIZED_ERROR)
        await db.commit()
        return

    version = await db.get(DeviceConfigVersion, job.version_id)
    if version is None:
        await _finish(db, job_id, claimed_at, "failed", "config version no longer exists")
        await db.commit()
        return

    # A version stored nested past the request bound is never sent to execution
    # (CFG-VER-3, issue #1842): the same fixed text the immediate apply answers.
    if stored_config_too_deep(version):
        await _finish(db, job_id, claimed_at, "failed", STORED_CONFIG_TOO_DEEP_DETAIL)
        await db.commit()
        return

    # Driver-capability gate, re-checked at fire time (issues #839/#840): the
    # schedule-time gate in apply_jobs.schedule_apply_job cannot see a driver
    # swapped after scheduling, and a job queued before that gate existed can
    # still be sitting pending. Uses the device's CURRENT driver, not the
    # version's frozen connection_type, so a swap is caught. A device row that
    # cannot be resolved is left alone (matches the schedule-time gate's
    # no-driver no-op); execution's own /execute/internal call is what would
    # surface that failure instead.
    device = await db.get(Device, job.device_id)
    if device is not None:
        driver = driver_for_device(device)
        if driver is not None and not connection_type_supports_configure(driver.connection_type):
            await _finish(db, job_id, claimed_at, "failed", DRIVER_CANNOT_CONFIGURE_ERROR)
            await db.commit()
            return

    # A claim that no longer holds its job sends nothing (issue #2301): the sweep took it
    # back while this scheduler was paused, and the job may be cancelled or sent since.
    held = await db.scalar(
        select(DeviceConfigApplyJob.id).where(*_held_by_this_claim(job_id, claimed_at))
    )
    # The reads are done: hold no pooled connection while execution works.
    await db.commit()
    if held is None:
        logger.warning("apply job %s is no longer held by this claim; not sent", job_id)
        return
    sent = _Sent(*await _post_internal_execute(client, job, version.config))
    if sent.status == _STILL_OUT:
        logger.warning("apply job %s: its run may still be going; asked for at each tick", job_id)
        return
    try:
        if sent.status == _NOT_STARTED:
            await _requeue_not_started(db, job_id, claimed_at, sent.error)
        else:
            await _record_outcome(db, job, claimed_at, sent)
    except Exception:
        # Not a crash to record as `failed`: execution knows how the run ended, or that it
        # has none, and the next ticks ask it.
        logger.exception("answer to apply job %s not stored; it is asked for again", job_id)


async def _settle_sent_jobs(
    session_factory: async_sessionmaker[AsyncSession], now: datetime
) -> list[uuid.UUID]:
    """Ask execution how the run of each `running` job ended, and store it (issue #2296,
    CFG-STATE-10). Returns the jobs the stale sweep must leave as they are.

    A job of another scheduler that is still firing it is asked about too: the outcome is
    the same one, and only one of the two writes stores it. A run execution has not
    finished when its claim is stale never will be (its process died): the job ends
    `failed` with a reason that says the outcome is not known, and is not sent again. A
    job with no run is left to the sweep. When execution does not answer, every job left
    stays `running`, and holds back the later applies of its device (`_in_turn`).
    """
    async with session_factory() as db:
        rows = await db.execute(
            select(DeviceConfigApplyJob.id, DeviceConfigApplyJob.claimed_at).where(
                DeviceConfigApplyJob.status == "running",
                DeviceConfigApplyJob.fired_at.is_(None),
                DeviceConfigApplyJob.claimed_at.is_not(None),
            )
        )
        running = [(job_id, _as_utc(claimed_at)) for job_id, claimed_at in rows]
    keep = [job_id for job_id, _ in running]
    if not running:
        return keep
    async with httpx.AsyncClient() as client:
        for job_id, claimed_at in running:
            try:
                run = await _read_run(client, _run_id(job_id, claimed_at))
            except _RunNotKnown as exc:
                logger.warning("apply scheduler: execution did not say how a run ended (%s)", exc)
                if isinstance(exc, _ExecutionNotReached):
                    break
                continue
            if run is None:
                keep.remove(job_id)
                continue
            stale = now - claimed_at > timedelta(seconds=stale_running_after())
            if run.status == _STILL_OUT:
                if not stale:
                    continue
                error = OUTCOME_NOT_KNOWN_ERROR.format(why="execution never finished the run")
                run = _Sent("failed", run.run_id, error)
            try:
                async with session_factory() as db:
                    job = await db.get(DeviceConfigApplyJob, job_id)
                    if job is not None:
                        await _record_outcome(db, job, claimed_at, run)
            except Exception:
                logger.exception("outcome of apply job %s not stored", job_id)
                if stale:
                    error = OUTCOME_NOT_KNOWN_ERROR.format(why="its outcome could not be stored")
                    await _mark_failed_in_fresh_session(session_factory, job_id, claimed_at, error)
    return keep


async def _list_due_job_ids(
    session_factory: async_sessionmaker[AsyncSession],
    now: datetime,
    keep: Collection[uuid.UUID] = (),
) -> list[uuid.UUID]:
    """Run the stale sweep (which leaves `keep`), then list the ids of the due jobs. The
    listing's session ends here, so its row locks are released before any claim (issue
    #1834)."""
    async with session_factory() as db:
        await _resweep_stale_running(db, now, keep=keep)
        return [job.id for job in await _due_jobs(db, now)]


async def _fire_jobs(
    session_factory: async_sessionmaker[AsyncSession],
    job_ids: list[uuid.UUID],
    client: httpx.AsyncClient,
) -> None:
    """Fire each job in a session of its own, one after another (issue #1834).

    One session per job, not one for the batch: a job whose `fire_job` raises
    leaves whatever it did to its own session (an aborted transaction, a dropped
    connection, expired instances, row locks), and that session is closed, which
    rolls it back, before the crash is recorded and before the next job is
    touched. So one job's failure never fails another job's claim, and the crash
    write never waits on a lock that session held. (A job left `pending` or `running`
    holds back the later applies of its own device: `_in_turn`.) The job id and the
    claim time are fixed before anything that can raise.
    """
    for job_id in job_ids:
        claimed_at = _utc_now()
        try:
            async with session_factory() as db:
                job = await db.get(DeviceConfigApplyJob, job_id)
                if job is None:
                    continue
                await fire_job(db, job, client, claimed_at=claimed_at)
        except Exception:
            logger.exception("fire_job crashed for job %s", job_id)
            await _mark_failed_in_fresh_session(
                session_factory, job_id, claimed_at, "scheduler crash"
            )


async def run_scheduler_loop(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Long-running poll loop. Cancellable via task.cancel().

    Each tick: settle the runs still out, re-queue stale-running rows, then fetch + fire
    due jobs. A tick
    that fails (e.g. DB unreachable) backs off exponentially up to a cap so a
    long outage does not keep hammering the upstream at the base interval. A
    successful tick resets the backoff to the base interval.
    """
    interval = settings.apply_scheduler_interval_seconds
    max_backoff = max(interval * 10, 300)
    current_backoff = interval
    logger.info("apply scheduler started; interval=%ss", interval)
    while True:
        tick_failed = False
        try:
            now = _utc_now()
            keep = await _settle_sent_jobs(session_factory, now)
            due_ids = await _list_due_job_ids(session_factory, now, keep)
            if due_ids:
                async with httpx.AsyncClient() as client:
                    await _fire_jobs(session_factory, due_ids, client)
        except asyncio.CancelledError:
            logger.info("apply scheduler cancelled; exiting loop")
            raise
        except Exception:
            logger.exception("apply scheduler tick failed")
            tick_failed = True

        current_backoff = min(current_backoff * 2, max_backoff) if tick_failed else interval

        try:
            await asyncio.sleep(current_backoff)
        except asyncio.CancelledError:
            raise
