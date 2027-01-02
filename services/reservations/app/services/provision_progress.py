"""How long a reservation waits for its instances, and what it heard while it waited
(issue #2584, RES-SWEEP-6, RES-PROGRESS-1 to RES-PROGRESS-5).

A reservation with dynamic requests stays PENDING_PROVISION until execution reports their
result. The backstop that ends it when no result comes measures SILENCE. Execution sends a
sign (`herd_common.provision_progress`) when it takes the request up, for each instance it
makes, and every few seconds while it works on any reservation event, and `record_progress`
writes each one on the rows it keeps waiting:

- the reservation it names, always;
- every other waiting reservation whose request may still be ahead of or in execution's
  hands, because execution takes one event at a time and that work is what stands before it.
  Not one whose request execution said it is done with, or is stuck in (a closed stage), and
  none for longer than PROVISION_QUEUE_LIMIT_SECONDS after it began to wait.

`overdue` is the one judgment of when the wait is over, read by the sweep's select and
again inside its compare-and-swap, so a sign that commits between the two keeps the row.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from herd_common.provision_progress import (
    CLOSED_STAGES,
    ProvisionProgress,
    ProvisionStage,
    parse_provision_progress,
)
from herd_common.timeutil import to_utc_instant
from sqlalchemy import and_, case, exists, false, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.reservation import (
    ProvisionFailure,
    Reservation,
    ReservationDynamicRequest,
    ReservationStatus,
)

logger = logging.getLogger(__name__)

# This service has been able to hear signs for as long as it matters.
HEARD_ALWAYS = datetime.min.replace(tzinfo=timezone.utc)


def has_dynamic_requests():
    return exists().where(ReservationDynamicRequest.reservation_id == Reservation.id)


def waiting_since():
    """When the row began to wait: provision_started_at, stamped by every transition INTO
    PENDING_PROVISION (issue #997), not updated_at: other writes do touch a stuck row (a
    purpose-category PATCH is allowed in every status, and the self-transition CAS guards
    rewrite the status), and each would restart the timeout. Rows that predate migration
    0017 have no stamp and fall back to updated_at."""
    return func.coalesce(Reservation.provision_started_at, Reservation.updated_at)


def last_heard():
    """When the row's silence began: the last sign recorded on it since it began to wait."""
    heard, since = Reservation.provision_progress_at, waiting_since()
    return case((heard > since, heard), else_=since)


def _keeps_waiting(now: datetime):
    """A row that execution's work on another event is a sign for."""
    return and_(
        Reservation.status == ReservationStatus.PENDING_PROVISION,
        or_(
            Reservation.provision_stage.is_(None),
            Reservation.provision_stage.not_in(CLOSED_STAGES),
        ),
        waiting_since() > now - timedelta(seconds=settings.provision_queue_limit_seconds),
        has_dynamic_requests(),
    )


async def record_progress(db: AsyncSession, sign: ProvisionProgress, now: datetime) -> None:
    """Write one sign, heard at `now`, on the rows it keeps waiting. The caller commits.

    The named row first, by itself: its update may wait for a writer that holds the row,
    while this transaction holds nothing. The others are taken with SKIP LOCKED, so this
    never waits while it holds a row; one that is skipped is being written, and the next
    sign finds it. Neither changes updated_at, nor a row that left PENDING_PROVISION.
    """
    if sign.reservation_id is not None:
        await db.execute(
            update(Reservation)
            .where(
                Reservation.id == sign.reservation_id,
                Reservation.status == ReservationStatus.PENDING_PROVISION,
                or_(
                    Reservation.provision_signed_at.is_(None),
                    Reservation.provision_signed_at < sign.occurred_at,
                ),
            )
            .values(
                provision_progress_at=now,
                provision_signed_at=sign.occurred_at,
                provision_stage=sign.stage.value,
                provision_made=sign.made,
                updated_at=Reservation.updated_at,
            )
            .execution_options(synchronize_session=False)
        )
    if sign.stage == ProvisionStage.STALLED:
        return
    others = select(Reservation.id).where(_keeps_waiting(now))
    if sign.reservation_id is not None:
        others = others.where(Reservation.id != sign.reservation_id)
    ids = (await db.scalars(others.with_for_update(skip_locked=True))).all()
    if ids:
        await db.execute(
            update(Reservation)
            .where(Reservation.id.in_(ids))
            .values(provision_progress_at=now, updated_at=Reservation.updated_at)
            .execution_options(synchronize_session=False)
        )


async def handle_progress_event(payload: dict, session_factory) -> None:
    """Record one delivered `provision.progress` event. Raises `ProvisionProgressRefused`
    for a payload outside the contract; anything else it raises is a retry."""
    sign = parse_provision_progress(payload)
    async with session_factory() as db:
        await record_progress(db, sign, datetime.now(timezone.utc))
        await db.commit()


class Hearing:
    """Since when this process has been able to hear signs (RES-PROGRESS-4).

    Silence proves nothing while nobody listens: after this service was down, or cut off
    from the broker, the signs of that time are still on their way. `listening` answers
    whether the consumer of signs is connected now; the sweep asks once a tick."""

    def __init__(self, listening: Callable[[], bool]) -> None:
        self._listening = listening
        self._since: datetime | None = None

    def since(self, now: datetime) -> datetime | None:
        """None while it cannot hear."""
        if not self._listening():
            self._since = None
        elif self._since is None:
            self._since = now
        return self._since


def overdue(now: datetime, heard_since: datetime | None):
    """The condition of a PENDING_PROVISION row with dynamic requests whose wait is over:

    - its own end time has passed; or
    - nothing was heard of it for PROVISION_TIMEOUT_SECONDS, all of which this service
      could hear (`heard_since`); or
    - nothing was heard for that long and it began to wait PROVISION_QUEUE_LIMIT_SECONDS
      before that, whether this service could hear or not.

    PROVISION_TIMEOUT_SECONDS of 0 leaves only the first.
    """
    timeout = timedelta(seconds=settings.provision_timeout_seconds)
    silent = false()
    if timeout:
        limit = timedelta(seconds=settings.provision_queue_limit_seconds)
        silent = last_heard() <= now - timeout
        if heard_since is None or heard_since > now - timeout:
            silent = and_(silent, waiting_since() <= now - timeout - limit)
    return and_(
        Reservation.status == ReservationStatus.PENDING_PROVISION,
        has_dynamic_requests(),
        or_(Reservation.end_time <= now, silent),
    )


_FAILURE_OF_STAGE = {
    ProvisionStage.MAKING: ProvisionFailure.STOPPED,
    ProvisionStage.RETRYING: ProvisionFailure.STOPPED,
    ProvisionStage.FINISHED: ProvisionFailure.RESULT_LOST,
    ProvisionStage.GAVE_UP: ProvisionFailure.GIVEN_UP,
    ProvisionStage.STALLED: ProvisionFailure.STEP_OVERRAN,
}


def failure_of(row: Reservation, now: datetime) -> ProvisionFailure:
    """Why an `overdue` row's wait ended, as a person is told it (RES-PROGRESS-5)."""
    if to_utc_instant(row.end_time) <= now:
        return ProvisionFailure.WINDOW_ENDED
    if row.provision_stage is not None:
        return _FAILURE_OF_STAGE.get(row.provision_stage, ProvisionFailure.STOPPED)
    since = to_utc_instant(row.provision_started_at or row.updated_at)
    waited_out = now - since > timedelta(seconds=settings.provision_queue_limit_seconds)
    if waited_out and row.provision_progress_at is not None:
        return ProvisionFailure.QUEUE_TOO_LONG
    return ProvisionFailure.NOT_STARTED


__all__ = [
    "HEARD_ALWAYS",
    "Hearing",
    "failure_of",
    "handle_progress_event",
    "overdue",
    "record_progress",
    "waiting_since",
]
