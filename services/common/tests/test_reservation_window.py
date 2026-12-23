"""Unit tests for herd_common.reservation_window (issue #1948).

The one implementation of a new reservation's window bounds, which reservations'
create and ai-orchestrator's window check both call: the UTC instant of a time, each bound
on both sides, 0 disabling the ahead bound and the duration cap, and the exact sentences.
"""

from datetime import UTC, datetime, timedelta, timezone

import pytest
from herd_common.reservation_window import (
    check_duration,
    check_start_bounds,
    start_ahead_text,
    window_instant,
)

NOW = datetime(2030, 3, 1, 9, 0, tzinfo=UTC)
US = timedelta(microseconds=1)


def _start_refusal(start: datetime, grace: int = 300, ahead: int = 86400) -> str | None:
    try:
        check_start_bounds(start, NOW, grace_seconds=grace, max_start_ahead_seconds=ahead)
    except ValueError as e:
        return str(e)
    return None


def test_the_past_grace_passes_at_the_bound_and_refuses_one_microsecond_older():
    assert _start_refusal(NOW - timedelta(seconds=300)) is None
    assert _start_refusal(NOW - timedelta(seconds=300) - US) == (
        "start_time is too far in the past (more than 300s before now)"
    )
    assert _start_refusal(NOW, grace=0) is None
    assert _start_refusal(NOW - US, grace=0) == (
        "start_time is too far in the past (more than 0s before now)"
    )


def test_the_ahead_bound_passes_at_the_bound_and_refuses_one_microsecond_later():
    assert _start_refusal(NOW + timedelta(days=1)) is None
    assert _start_refusal(NOW + timedelta(days=1) + US) == (
        "start_time is too far in the future (more than 1 day after now)"
    )


def test_zero_disables_the_ahead_bound_even_at_the_end_of_the_calendar():
    assert _start_refusal(datetime(9999, 12, 31, 23, 59, tzinfo=UTC), ahead=0) is None


def test_a_bound_larger_than_a_timedelta_can_hold_refuses_nothing_ahead():
    assert _start_refusal(datetime(9999, 12, 31, 23, 59, tzinfo=UTC), ahead=10**15) is None


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (365 * 86400, "365 days"),
        (86400, "1 day"),
        (2 * 86400, "2 days"),
        (90000, "90000s"),
        (86401, "86401s"),
    ],
)
def test_the_ahead_bound_is_named_in_whole_days_or_else_seconds(seconds, text):
    assert start_ahead_text(seconds) == text


def test_the_duration_cap_passes_at_the_cap_and_refuses_one_microsecond_more():
    check_duration(NOW, NOW + timedelta(seconds=3600), max_duration_seconds=3600)
    with pytest.raises(ValueError) as exc_info:
        check_duration(NOW, NOW + timedelta(seconds=3600) + US, max_duration_seconds=3600)
    assert str(exc_info.value) == "reservation duration exceeds the maximum of 3600s"


def test_a_duration_cap_of_zero_bounds_nothing():
    check_duration(NOW, NOW + timedelta(days=100000), max_duration_seconds=0)


def test_a_time_is_the_utc_instant_it_names_whatever_its_form():
    plus_five = timezone(timedelta(hours=5))
    for value in (NOW, NOW.replace(tzinfo=None), NOW.astimezone(plus_five)):
        instant = window_instant(value, "start_time")
        assert (instant, instant.tzinfo) == (NOW, UTC)


@pytest.mark.parametrize(
    ("last", "past"),
    [
        (
            datetime(1, 1, 1, 5, tzinfo=timezone(timedelta(hours=5))),
            datetime(1, 1, 1, 4, 59, 59, 999999, tzinfo=timezone(timedelta(hours=5))),
        ),
        (
            datetime(9999, 12, 31, 22, 59, 59, 999999, tzinfo=timezone(timedelta(hours=-1))),
            datetime(9999, 12, 31, 23, tzinfo=timezone(timedelta(hours=-1))),
        ),
    ],
    ids=["year 1", "year 9999"],
)
def test_a_time_with_no_utc_equivalent_is_refused_naming_its_field(last, past):
    window_instant(last, "end_time")
    with pytest.raises(ValueError) as refused:
        window_instant(past, "end_time")
    assert str(refused.value) == (
        "end_time must fall between 0001-01-01T00:00:00Z and 9999-12-31T23:59:59.999999Z "
        "once converted to UTC"
    )
    assert refused.value.__cause__ is None
