"""The `device.activity` contract (issue #1944, RES-ACTIVITY-6, CFG-RUN-11).

The builder writes exactly the contract's keys; the parser takes exactly those keys
plus the outbox's `event_id`, and refuses every malformed field and every extra key
with a fixed text that never holds the value it refused.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from herd_common import activity
from herd_common.activity import (
    ACTIVITY_EVENT,
    ACTIVITY_EVENT_KEYS,
    ActivityEventRefused,
    ActivityKind,
    build_activity_event,
    parse_activity_event,
)

DEVICE = uuid.UUID("6f0e8c7a-1111-4a2b-9c3d-000000000001")
RESERVATION = uuid.UUID("6f0e8c7a-2222-4a2b-9c3d-000000000002")
EVENT_ID = uuid.UUID("6f0e8c7a-3333-4a2b-9c3d-000000000003")
AT = datetime(2026, 12, 9, 10, 59, 59, 999999, tzinfo=timezone.utc)
# Text no refusal may ever quote.
MARKER = "marker-value-0b7e"
# A JSON number of 32 decimal digits: as text it would read as the 32 hex digits of a
# UUID, so only the parser's string check refuses it.
HEX_DIGITS_NUMBER = 12345678901234567890123456789012


def _delivered(**overrides) -> dict:
    payload = build_activity_event(
        device_id=DEVICE, reservation_id=RESERVATION, kind=ActivityKind.RUN_USER, occurred_at=AT
    )
    return {**payload, "event_id": str(EVENT_ID), **overrides}


def test_the_kinds_are_exactly_the_five_of_the_contract():
    assert [k.value for k in ActivityKind] == [
        "run_user",
        "run_api_token",
        "run_scheduled_apply",
        "run_retry",
        "config_version",
    ]


def test_the_builder_writes_exactly_the_contract_keys():
    payload = build_activity_event(
        device_id=DEVICE, reservation_id=None, kind=ActivityKind.RUN_RETRY, occurred_at=AT
    )
    assert (
        set(payload)
        == ACTIVITY_EVENT_KEYS
        == {
            "event",
            "device_id",
            "reservation_id",
            "kind",
            "occurred_at",
        }
    )
    assert payload == {
        "event": ACTIVITY_EVENT,
        "device_id": str(DEVICE),
        "reservation_id": None,
        "kind": "run_retry",
        "occurred_at": "2026-12-09T10:59:59.999999+00:00",
    }


def test_the_builder_writes_the_utc_instant_of_an_offset_time():
    at = datetime(2026, 12, 9, 12, 30, tzinfo=timezone(timedelta(hours=2)))
    payload = build_activity_event(
        device_id=DEVICE, reservation_id=RESERVATION, kind="run_user", occurred_at=at
    )
    assert payload["occurred_at"] == "2026-12-09T10:30:00+00:00"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"kind": "run_health_poll"},
        {"kind": "RUN_USER"},
        {"occurred_at": datetime(2026, 12, 9, 10, 0)},
    ],
    ids=["unknown-kind", "kind-case", "naive-time"],
)
def test_the_builder_refuses_a_kind_outside_the_set_or_a_naive_time(kwargs):
    base = {
        "device_id": DEVICE,
        "reservation_id": None,
        "kind": ActivityKind.RUN_USER,
        "occurred_at": AT,
    }
    with pytest.raises(ValueError):
        build_activity_event(**{**base, **kwargs})


@pytest.mark.parametrize("kind", list(ActivityKind))
@pytest.mark.parametrize("reservation_id", [RESERVATION, None])
def test_builder_and_parser_round_trip(kind, reservation_id):
    payload = build_activity_event(
        device_id=DEVICE, reservation_id=reservation_id, kind=kind, occurred_at=AT
    )
    event = parse_activity_event({**payload, "event_id": str(EVENT_ID)})
    assert event == activity.ActivityEvent(
        event_id=EVENT_ID,
        device_id=DEVICE,
        reservation_id=reservation_id,
        kind=kind,
        occurred_at=AT,
    )
    assert event.occurred_at.tzinfo is timezone.utc


def test_the_parser_converts_an_offset_time_to_utc():
    event = parse_activity_event(_delivered(occurred_at="2026-12-09T12:30:00+02:00"))
    assert event.occurred_at == datetime(2026, 12, 9, 10, 30, tzinfo=timezone.utc)
    assert event.occurred_at.utcoffset() == timedelta(0)
    assert parse_activity_event(_delivered(occurred_at="2026-12-09T10:30:00Z")).occurred_at == (
        datetime(2026, 12, 9, 10, 30, tzinfo=timezone.utc)
    )


# Each malformed payload and the exact text it is refused with. Every value that a
# test could find quoted is MARKER or holds it.
REFUSALS = {
    "a list": ([MARKER], activity.NOT_AN_OBJECT),
    "a string": (MARKER, activity.NOT_AN_OBJECT),
    "null": (None, activity.NOT_AN_OBJECT),
    "an extra key": (_delivered(**{MARKER: MARKER}), activity.OUTSIDE_THE_CONTRACT),
    "a user id": (_delivered(user_id=MARKER), activity.OUTSIDE_THE_CONTRACT),
    "a config": (_delivered(config={"hostname": MARKER}), activity.OUTSIDE_THE_CONTRACT),
    "wrong event": (_delivered(event=MARKER), activity.WRONG_EVENT),
    "event null": (_delivered(event=None), activity.WRONG_EVENT),
    "bad event_id": (_delivered(event_id=MARKER), activity.BAD_EVENT_ID),
    "event_id null": (_delivered(event_id=None), activity.BAD_EVENT_ID),
    "event_id 32-digit number": (_delivered(event_id=HEX_DIGITS_NUMBER), activity.BAD_EVENT_ID),
    "bad device_id": (_delivered(device_id=MARKER), activity.BAD_DEVICE_ID),
    "device_id number": (_delivered(device_id=12345), activity.BAD_DEVICE_ID),
    "device_id null": (_delivered(device_id=None), activity.BAD_DEVICE_ID),
    "device_id 32-digit number": (
        _delivered(device_id=HEX_DIGITS_NUMBER),
        activity.BAD_DEVICE_ID,
    ),
    "bad reservation_id": (_delivered(reservation_id=MARKER), activity.BAD_RESERVATION_ID),
    "reservation_id list": (_delivered(reservation_id=[MARKER]), activity.BAD_RESERVATION_ID),
    "reservation_id 32-digit number": (
        _delivered(reservation_id=HEX_DIGITS_NUMBER),
        activity.BAD_RESERVATION_ID,
    ),
    "unknown kind": (_delivered(kind=MARKER), activity.BAD_KIND),
    "kind of a poll": (_delivered(kind="health_poll"), activity.BAD_KIND),
    "kind upper case": (_delivered(kind="RUN_USER"), activity.BAD_KIND),
    "kind null": (_delivered(kind=None), activity.BAD_KIND),
    "naive time": (_delivered(occurred_at="2026-12-09T10:00:00"), activity.BAD_OCCURRED_AT),
    "a date only": (_delivered(occurred_at="2026-12-09"), activity.BAD_OCCURRED_AT),
    "not a time": (_delivered(occurred_at=MARKER), activity.BAD_OCCURRED_AT),
    "time as number": (_delivered(occurred_at=1765274400), activity.BAD_OCCURRED_AT),
    "time before year 1 in utc": (
        _delivered(occurred_at="0001-01-01T00:00:00+05:00"),
        activity.BAD_OCCURRED_AT,
    ),
}


@pytest.mark.parametrize("case", REFUSALS, ids=list(REFUSALS))
def test_the_parser_refuses_each_malformed_field_with_fixed_text(case):
    payload, text = REFUSALS[case]
    with pytest.raises(ActivityEventRefused) as refused:
        parse_activity_event(payload)
    assert str(refused.value) == text
    assert MARKER not in str(refused.value)


@pytest.mark.parametrize("key", sorted(ACTIVITY_EVENT_KEYS | {"event_id"}))
def test_the_parser_refuses_each_missing_key_by_name(key):
    payload = _delivered()
    del payload[key]
    with pytest.raises(ActivityEventRefused) as refused:
        parse_activity_event(payload)
    assert str(refused.value) == f"the activity event lacks the key {key}"


def test_every_refusal_text_is_fixed():
    """No refusal is built from the payload: each text is a module constant."""
    texts = {text for _payload, text in REFUSALS.values()}
    constants = {
        value
        for name, value in vars(activity).items()
        if name.isupper()
        and isinstance(value, str)
        and name.startswith(("NOT_", "OUT", "WRO", "BAD"))
    }
    assert texts == constants
