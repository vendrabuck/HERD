"""A commit refuses, before its first call to another service, what the booking would
refuse for what the request itself says (issue #2223, AI-COMMIT-2).

The window goes through `app.services.booking_window.booking_window`, whose checks are the
ones reservations' create runs (`herd_common.reservation_window`), and a device id through
the type reservations' `device_ids` has. `tests/unit/test_commit_booking_bounds_parity.py`
pins that the two services make the same checks; this file pins what the commit answers.
"""

from datetime import datetime, timedelta, timezone

import pytest
from app import config as config_module
from app.services.booking_window import booking_window

from tests._commit_route import DEVICE_A, DEVICE_B, commit, commit_body

NOW = datetime(2030, 3, 1, 9, 0, tzinfo=timezone.utc)
US = timedelta(microseconds=1)
HOUR = timedelta(hours=1)

ALL_STEPS = ["devices", "ports", "create", "save", "validate", "book", "push"]


@pytest.fixture
def bounds(monkeypatch):
    """Small bounds, so each one can be met and passed on its own."""

    def _set(grace=300, ahead=86400, cap=7200):
        monkeypatch.setattr(config_module.settings, "reservation_start_grace_seconds", grace)
        monkeypatch.setattr(config_module.settings, "reservation_max_start_ahead_seconds", ahead)
        monkeypatch.setattr(config_module.settings, "reservation_max_duration_seconds", cap)

    _set()
    return _set


def _refusal(start: datetime, end: datetime) -> str | None:
    try:
        booking_window(start, end, NOW)
    except ValueError as exc:
        return str(exc)
    return None


@pytest.mark.parametrize(
    ("at", "past", "sentence"),
    [
        (
            (NOW - timedelta(seconds=300), NOW + HOUR),
            (NOW - timedelta(seconds=300) - US, NOW + HOUR),
            "start_time is too far in the past (more than 300s before now)",
        ),
        (
            (NOW + timedelta(days=1), NOW + timedelta(days=1) + HOUR),
            (NOW + timedelta(days=1) + US, NOW + timedelta(days=1) + HOUR),
            "start_time is too far in the future (more than 1 day after now)",
        ),
        (
            (NOW + HOUR, NOW + 3 * HOUR),
            (NOW + HOUR, NOW + 3 * HOUR + US),
            "reservation duration exceeds the maximum of 7200s",
        ),
        ((NOW, NOW + US), (NOW, NOW), "end_time must be after start_time"),
    ],
    ids=["grace", "ahead", "duration", "order"],
)
def test_each_bound_passes_at_its_limit_and_refuses_just_past_it(bounds, at, past, sentence):
    assert _refusal(*at) is None
    assert _refusal(*past) == sentence


def test_a_bound_of_zero_is_off_and_a_grace_of_zero_takes_now(bounds):
    bounds(grace=0, ahead=0, cap=0)
    assert _refusal(NOW, NOW + timedelta(days=4000)) is None
    assert _refusal(NOW + timedelta(days=4000), NOW + timedelta(days=9000)) is None
    assert _refusal(NOW - US, NOW + HOUR) == (
        "start_time is too far in the past (more than 0s before now)"
    )


def test_the_window_is_judged_by_the_instants_whatever_the_forms(bounds):
    naive = NOW.replace(tzinfo=None)
    plus_five = timezone(timedelta(hours=5))
    assert booking_window(naive, (NOW + HOUR).astimezone(plus_five), NOW) == (NOW, NOW + HOUR)


@pytest.mark.parametrize("case", ["past", "ahead", "duration", "start range", "end range"])
async def test_a_window_the_booking_refuses_is_refused_with_no_call_to_a_service(bounds, case):
    now = datetime.now(timezone.utc)
    start, end, sentence = {
        "past": (
            (now - timedelta(seconds=330)).isoformat(),
            (now + HOUR).isoformat(),
            "start_time is too far in the past (more than 300s before now)",
        ),
        "ahead": (
            (now + timedelta(days=1, seconds=30)).isoformat(),
            (now + timedelta(days=1, hours=1)).isoformat(),
            "start_time is too far in the future (more than 1 day after now)",
        ),
        "duration": (
            (now + HOUR).isoformat(),
            (now + 3 * HOUR + timedelta(seconds=1)).isoformat(),
            "reservation duration exceeds the maximum of 7200s",
        ),
        "start range": (
            "0001-01-01T00:00:00+05:00",
            (now + HOUR).isoformat(),
            "start_time must fall between 0001-01-01T00:00:00Z and "
            "9999-12-31T23:59:59.999999Z once converted to UTC",
        ),
        "end range": (
            (now + HOUR).isoformat(),
            "9999-12-31T23:59:59-01:00",
            "end_time must fall between 0001-01-01T00:00:00Z and "
            "9999-12-31T23:59:59.999999Z once converted to UTC",
        ),
    }[case]
    resp, called = await commit(body=commit_body(start_time=start, end_time=end))
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": sentence}
    assert called == []


@pytest.mark.parametrize("case", ["past", "ahead", "duration"])
async def test_a_window_just_inside_each_bound_is_booked(bounds, case):
    """The door is never stricter than the booking: 30 seconds inside the grace and the
    ahead bound, and exactly the duration cap, are sent on."""
    now = datetime.now(timezone.utc)
    start, end = {
        "past": (now - timedelta(seconds=270), now + HOUR),
        "ahead": (now + timedelta(days=1, seconds=-30), now + timedelta(days=1, hours=1)),
        "duration": (now + HOUR, now + 3 * HOUR),
    }[case]
    resp, called = await commit(
        body=commit_body(start_time=start.isoformat(), end_time=end.isoformat())
    )
    assert resp.status_code == 200, resp.text
    assert called == ALL_STEPS


@pytest.mark.parametrize(
    "spelled",
    [
        DEVICE_B,
        DEVICE_B.upper(),
        DEVICE_B.replace("-", ""),
        f"{{{DEVICE_B}}}",
        f"urn:uuid:{DEVICE_B}",
    ],
)
async def test_a_device_id_is_taken_in_each_spelling_the_booking_takes(spelled):
    body = commit_body()
    body["devices"][1]["device_id"] = spelled
    resp, called = await commit(body=body)
    assert resp.status_code == 200, resp.text
    assert called == ALL_STEPS
    assert resp.json()["config_results"][1]["device_id"] == spelled


@pytest.mark.parametrize(
    "text",
    [
        "not-a-uuid",
        "",
        f" {DEVICE_B}",
        DEVICE_B[:-1],
        # Python's own `uuid.UUID` reads the next two; the booking does not.
        f"{{{DEVICE_B.replace('-', '')}}}",
        DEVICE_B.replace("-", "", 1),
    ],
)
async def test_a_device_id_the_booking_refuses_is_refused_with_no_call_to_a_service(text):
    body = commit_body()
    body["devices"][1]["device_id"] = text
    resp, called = await commit(body=body)
    assert resp.status_code == 422, resp.text
    [error] = resp.json()["detail"]
    assert (error["type"], error["loc"]) == (
        "uuid_parsing",
        ["body", "devices", 1, "device_id"],
    )
    assert error["msg"].startswith("Input should be a valid UUID, ")
    assert called == []


async def test_a_device_id_is_forwarded_as_written():
    """The check does not rewrite the id: the first device is read by its own spelling."""
    body = commit_body(elements=[], apply_configs=False)
    body["edges"] = body["edges"][:1]
    body["devices"][0]["device_id"] = DEVICE_A.upper()
    resp, called = await commit(body=body)
    assert resp.status_code == 200, resp.text
    assert called == ["devices", "create", "save", "validate", "book"]
