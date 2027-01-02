"""The signs of work execution's reservation consumer gives (issue #2584, DYN-SIGN-1 to
DYN-SIGN-4).

Reservations fails a booking of instances once it has heard nothing about it for
`PROVISION_TIMEOUT_SECONDS`. The consumer takes one event at a time and a request can wait
behind others for longer than that, so what it has to hear is that the consumer is at
work, on that request or on another event. `WorkSigns.carry` runs the handling of one
message and stages the signs (`herd_common.provision_progress`) in the outbox beside it:

- for a request for instances: when it is taken up and when the consumer is done with it or
  puts it back (the instance made in between is staged by `dynamic_instance_service
  .mark_active`, in the transaction that makes the row ACTIVE);
- for every event: one each `SIGN_EVERY_SECONDS` of unbroken work.

A sign says that the work MOVES, not that the process lives: each step is given a time by
which it must end (`allow`), and past it no sign is given any more. A request whose step
overran is reported STALLED once, and as MAKING again if the step does return. So a create
that never returns is not hidden by a process that is otherwise well.

A sign that cannot be staged is logged and changes nothing about the work itself.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic

from herd_common.jetstream import decode_event_object
from herd_common.provision_progress import SIGN_EVERY_SECONDS, ProvisionStage

from app.services.dynamic_instance_service import stage_progress

logger = logging.getLogger(__name__)

PROVISION_REQUESTED_EVENT = "reservation.provision_requested"

# What the handler may take between two driver calls: reads of the other services with
# their retries, its own statements, a wait for a lock.
BETWEEN_STEPS_SECONDS = 120.0
# A sign is staged beside the work, never in its way for longer than this.
STAGE_TIMEOUT_SECONDS = 10.0


@dataclass
class _Work:
    """The event in hand. `reservation_id` is set for a request for instances only."""

    reservation_id: uuid.UUID | None
    step_ends_by: float
    stalled: bool = False
    gave_up: bool = False


_in_hand: ContextVar[_Work | None] = ContextVar("execution_work_in_hand", default=None)


def allow(seconds: float) -> None:
    """The step that starts now may take `seconds`, and what follows it until the next
    step `BETWEEN_STEPS_SECONDS` more. Nothing outside the consumer."""
    work = _in_hand.get()
    if work is not None:
        work.step_ends_by = monotonic() + seconds + BETWEEN_STEPS_SECONDS


def give_up() -> None:
    """The request in hand ends here with an instance not made."""
    work = _in_hand.get()
    if work is not None:
        work.gave_up = True


def _requested_reservation(data: bytes) -> uuid.UUID | None:
    event = decode_event_object(data)
    if event is None or event.get("event") != PROVISION_REQUESTED_EVENT:
        return None
    try:
        return uuid.UUID(str(event.get("reservation_id")))
    except ValueError:
        return None


class WorkSigns:
    """The consumer's signs; one for the process, since it does one thing at a time."""

    def __init__(self, every_seconds: float = SIGN_EVERY_SECONDS) -> None:
        self._every = every_seconds
        # When the next sign is due, and when the work before it ended: a pause as long as
        # the interval ends the unbroken work, so a short event on a quiet system gives none.
        self._due = 0.0
        self._ended = float("-inf")

    async def carry(
        self, data: bytes, session_factory: Callable, handle: Callable[[], Awaitable[str]]
    ) -> str:
        """Await `handle`, which settles the message and answers 'ack', 'nak', or 'dlq',
        giving the signs beside it. Returns its answer; whatever it raises passes through,
        with no closing sign, since the message is then not settled."""
        started = monotonic()
        if started - self._ended >= self._every:
            self._due = started + self._every
        work = _Work(_requested_reservation(data), started + BETWEEN_STEPS_SECONDS)
        token = _in_hand.set(work)
        if work.reservation_id is not None:
            await self._sign(session_factory, work, ProvisionStage.MAKING)
        done = asyncio.Event()
        beside = asyncio.create_task(self._while_working(session_factory, work, done))
        try:
            outcome = await handle()
            done.set()
            await beside
        finally:
            beside.cancel()
            await asyncio.gather(beside, return_exceptions=True)
            _in_hand.reset(token)
            self._ended = monotonic()
        if work.reservation_id is not None:
            await self._sign(session_factory, work, _closing_stage(outcome, work))
        elif monotonic() >= self._due and not work.stalled:
            # It came due as the event ended: many short events in a row are work too.
            await self._sign(session_factory, work, ProvisionStage.MAKING)
        return outcome

    async def _while_working(
        self, session_factory: Callable, work: _Work, done: asyncio.Event
    ) -> None:
        while not done.is_set():
            try:
                await asyncio.wait_for(done.wait(), max(self._due - monotonic(), 0))
                return
            except asyncio.TimeoutError:
                pass
            if monotonic() <= work.step_ends_by:
                work.stalled = False
                await self._sign(session_factory, work, ProvisionStage.MAKING)
            else:
                if not work.stalled:
                    self._log_stalled(work)
                    if work.reservation_id is not None:
                        await self._sign(session_factory, work, ProvisionStage.STALLED)
                work.stalled = True
                self._due = monotonic() + self._every

    async def _sign(self, session_factory: Callable, work: _Work, stage: ProvisionStage) -> None:
        self._due = monotonic() + self._every
        try:
            await asyncio.wait_for(
                _stage_sign(session_factory, work.reservation_id, stage), STAGE_TIMEOUT_SECONDS
            )
        except Exception as exc:
            logger.warning(
                "Could not stage a sign of work (%s)",
                type(exc).__name__,
                extra={
                    "action": "provision_progress_not_staged",
                    "reservation_id": str(work.reservation_id) if work.reservation_id else None,
                },
            )

    def _log_stalled(self, work: _Work) -> None:
        logger.warning(
            "The event in hand is at a step that has run past its time limit",
            extra={
                "action": "consumer_step_overran",
                "reservation_id": str(work.reservation_id) if work.reservation_id else None,
            },
        )


def _closing_stage(outcome: str, work: _Work) -> ProvisionStage:
    if outcome == "nak":
        return ProvisionStage.RETRYING
    if outcome == "dlq" or work.gave_up:
        return ProvisionStage.GAVE_UP
    return ProvisionStage.FINISHED


async def _stage_sign(
    session_factory: Callable, reservation_id: uuid.UUID | None, stage: ProvisionStage
) -> None:
    async with session_factory() as db:
        await stage_progress(db, reservation_id, stage)
        await db.commit()
