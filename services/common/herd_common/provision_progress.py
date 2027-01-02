"""The `provision.progress` event: what execution's consumer tells reservations about the
work it does on reservation events (issue #2584, DYN-SIGN-1).

Execution stages one in its outbox, on `HERD_EXECUTION`, whenever it takes a
`reservation.provision_requested` event up, makes an instance, puts the event back for
another try, or is done with it, and every `SIGN_EVERY_SECONDS` while it goes on working
on any reservation event. Reservations measures `PROVISION_TIMEOUT_SECONDS` from the last
one it heard (RES-SWEEP-6).

`reservation_id` names the reservation whose instances the work is for, with its `stage`
and the number of its instances `made` so far. All three are null when the event in hand
is not a request for instances: the sign then says only that the consumer is at work.

The payload never carries a driver's text, an error, or a device.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator

from herd_common.timeutil import to_utc_instant

PROVISION_PROGRESS_EVENT = "provision.progress"
PROVISION_PROGRESS_SUBJECT = "herd.execution.provision_progress"

# The longest execution's consumer works without a sign. Far under the smallest timeout an
# operator has a use for, and four small messages a minute at the most.
SIGN_EVERY_SECONDS = 15.0


class ProvisionStage(enum.StrEnum):
    """Where execution is with one reservation's request for instances."""

    # It has the request in hand.
    MAKING = "making"
    # A try failed in a way that may pass; the broker delivers the request again.
    RETRYING = "retrying"
    # Every instance is made and the result was sent.
    FINISHED = "finished"
    # It is done with the request and not every instance is made.
    GAVE_UP = "gave_up"
    # It has the request in hand, and the step it is at has run past its own time limit.
    STALLED = "stalled"


# Execution does nothing more for a request in one of these unless it says so again, so its
# work on other events tells nothing about that reservation.
CLOSED_STAGES = frozenset({ProvisionStage.FINISHED, ProvisionStage.GAVE_UP, ProvisionStage.STALLED})


class ProvisionProgressRefused(ValueError):
    """A payload outside the contract. Its text is fixed and names no value from it."""


REFUSED = "the provision progress event is not in the contract's form"


class ProvisionProgress(BaseModel):
    """A `provision.progress` payload; `occurred_at` is execution's clock."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    event: Literal["provision.progress"] = PROVISION_PROGRESS_EVENT
    event_id: uuid.UUID | None = None
    reservation_id: uuid.UUID | None
    stage: ProvisionStage | None
    made: Annotated[int, Field(strict=True, ge=0, le=10_000)] | None
    occurred_at: AwareDatetime

    @model_validator(mode="after")
    def names_a_reservation_whole_or_not_at_all(self) -> ProvisionProgress:
        named = [value is not None for value in (self.reservation_id, self.stage, self.made)]
        if any(named) and not all(named):
            raise ValueError("reservation_id, stage and made go together")
        return self


def build_provision_progress(
    *,
    reservation_id: uuid.UUID | None,
    stage: ProvisionStage | None,
    made: int | None,
    occurred_at: datetime,
) -> dict:
    """The payload of one sign, without `event_id` (the outbox adds it). Raises
    ValueError (pydantic's) for values that do not go together."""
    sign = ProvisionProgress(
        reservation_id=reservation_id, stage=stage, made=made, occurred_at=occurred_at
    )
    return sign.model_dump(mode="json", exclude={"event_id"})


def parse_provision_progress(payload: object) -> ProvisionProgress:
    """Read a delivered payload; `occurred_at` comes back in UTC. Raises
    `ProvisionProgressRefused`, with one fixed text, for anything outside the contract."""
    try:
        sign = ProvisionProgress.model_validate(payload)
        return sign.model_copy(update={"occurred_at": to_utc_instant(sign.occurred_at)})
    except (ValidationError, OverflowError):
        raise ProvisionProgressRefused(REFUSED) from None


__all__ = [
    "CLOSED_STAGES",
    "PROVISION_PROGRESS_EVENT",
    "PROVISION_PROGRESS_SUBJECT",
    "SIGN_EVERY_SECONDS",
    "ProvisionProgress",
    "ProvisionProgressRefused",
    "ProvisionStage",
    "build_provision_progress",
    "parse_provision_progress",
]
