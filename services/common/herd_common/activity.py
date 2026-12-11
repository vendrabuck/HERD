"""The `device.activity` event: one counted action on a device through HERD (issue #1944).

A producer builds the payload with `build_activity_event` and stages it through its
transactional outbox (`herd_common.outbox.enqueue_event`, which adds `event_id`); a
consumer reads a delivered payload with `parse_activity_event`. The payload holds
exactly `ACTIVITY_EVENT_KEYS` plus the outbox's `event_id`:

- `event`: always `device.activity`;
- `device_id`: the device acted on, a UUID string;
- `reservation_id`: the reservation the action named, a UUID string, or null when it
  named none;
- `kind`: one `ActivityKind` value, what the action was;
- `occurred_at`: when it happened, an ISO 8601 time in UTC with its offset.

Nothing else goes in: never configuration text, a run's arguments or error, a driver's
or a model's text, or a user id. The parser refuses any other key, a missing key, a
kind outside the set, an id that is not a UUID string, and an `occurred_at` without an
offset, each with a fixed text (`ActivityEventRefused`) that quotes no value from the
payload.
"""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass
from datetime import datetime

from herd_common.timeutil import to_utc_instant

ACTIVITY_EVENT = "device.activity"
# Execution's stream (`HERD_EXECUTION`, `herd.execution.*`) carries it on this subject.
ACTIVITY_SUBJECT = "herd.execution.activity"
EVENT_ID_KEY = "event_id"
ACTIVITY_EVENT_KEYS = frozenset({"event", "device_id", "reservation_id", "kind", "occurred_at"})


class ActivityKind(enum.StrEnum):
    """What a counted action was."""

    RUN_USER = "run_user"
    RUN_API_TOKEN = "run_api_token"
    RUN_SCHEDULED_APPLY = "run_scheduled_apply"
    RUN_RETRY = "run_retry"
    CONFIG_VERSION = "config_version"


_KINDS = frozenset(kind.value for kind in ActivityKind)


class ActivityEventRefused(ValueError):
    """A payload the contract refuses. Its text is one of the fixed texts below and
    names no value from the payload."""


NOT_AN_OBJECT = "the activity event is not a JSON object"
OUTSIDE_THE_CONTRACT = "the activity event holds a key outside the contract"
MISSING_KEY = "the activity event lacks the key {key}"
WRONG_EVENT = "the activity event's event is not device.activity"
BAD_DEVICE_ID = "the activity event's device_id is not a UUID string"
BAD_RESERVATION_ID = "the activity event's reservation_id is neither null nor a UUID string"
BAD_EVENT_ID = "the activity event's event_id is not a UUID string"
BAD_KIND = "the activity event's kind is not one of the counted kinds"
BAD_OCCURRED_AT = "the activity event's occurred_at is not an ISO 8601 time with an offset"


@dataclass(frozen=True)
class ActivityEvent:
    """A parsed `device.activity` payload; `occurred_at` is aware and in UTC."""

    event_id: uuid.UUID
    device_id: uuid.UUID
    reservation_id: uuid.UUID | None
    kind: ActivityKind
    occurred_at: datetime


def build_activity_event(
    *,
    device_id: uuid.UUID,
    reservation_id: uuid.UUID | None,
    kind: ActivityKind,
    occurred_at: datetime,
) -> dict[str, str | None]:
    """The payload for one counted action, without `event_id` (the outbox adds it).

    Raises ValueError for a `kind` outside `ActivityKind` and for an `occurred_at`
    without an offset; `occurred_at` is written as its UTC instant.
    """
    kind = ActivityKind(kind)
    if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
        raise ValueError("occurred_at must carry an offset")
    return {
        "event": ACTIVITY_EVENT,
        "device_id": str(uuid.UUID(str(device_id))),
        "reservation_id": None if reservation_id is None else str(uuid.UUID(str(reservation_id))),
        "kind": kind.value,
        "occurred_at": to_utc_instant(occurred_at).isoformat(),
    }


def _uuid(value: object, refusal: str) -> uuid.UUID:
    if not isinstance(value, str):
        raise ActivityEventRefused(refusal)
    try:
        return uuid.UUID(value)
    except ValueError:
        raise ActivityEventRefused(refusal) from None


def _occurred_at(value: object) -> datetime:
    if not isinstance(value, str):
        raise ActivityEventRefused(BAD_OCCURRED_AT)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ActivityEventRefused(BAD_OCCURRED_AT) from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ActivityEventRefused(BAD_OCCURRED_AT)
    try:
        return to_utc_instant(parsed)
    except OverflowError:
        raise ActivityEventRefused(BAD_OCCURRED_AT) from None


def parse_activity_event(payload: object) -> ActivityEvent:
    """Read a delivered payload: exactly `ACTIVITY_EVENT_KEYS` and `event_id`.

    Raises `ActivityEventRefused` with a fixed text for anything else. The checks run
    in this order, so a payload with several faults is refused for the first: not an
    object, a key outside the contract, a missing key (in sorted key order), `event`,
    `event_id`, `device_id`, `reservation_id`, `kind`, `occurred_at`.
    """
    if not isinstance(payload, dict):
        raise ActivityEventRefused(NOT_AN_OBJECT)
    expected = ACTIVITY_EVENT_KEYS | {EVENT_ID_KEY}
    if any(key not in expected for key in payload):
        raise ActivityEventRefused(OUTSIDE_THE_CONTRACT)
    for key in sorted(expected):
        if key not in payload:
            raise ActivityEventRefused(MISSING_KEY.format(key=key))
    if payload["event"] != ACTIVITY_EVENT:
        raise ActivityEventRefused(WRONG_EVENT)
    event_id = _uuid(payload[EVENT_ID_KEY], BAD_EVENT_ID)
    device_id = _uuid(payload["device_id"], BAD_DEVICE_ID)
    raw_reservation = payload["reservation_id"]
    reservation_id = None if raw_reservation is None else _uuid(raw_reservation, BAD_RESERVATION_ID)
    raw_kind = payload["kind"]
    if not isinstance(raw_kind, str) or raw_kind not in _KINDS:
        raise ActivityEventRefused(BAD_KIND)
    return ActivityEvent(
        event_id=event_id,
        device_id=device_id,
        reservation_id=reservation_id,
        kind=ActivityKind(raw_kind),
        occurred_at=_occurred_at(payload["occurred_at"]),
    )


__all__ = [
    "ACTIVITY_EVENT",
    "ACTIVITY_EVENT_KEYS",
    "ACTIVITY_SUBJECT",
    "ActivityEvent",
    "ActivityEventRefused",
    "ActivityKind",
    "build_activity_event",
    "parse_activity_event",
]
