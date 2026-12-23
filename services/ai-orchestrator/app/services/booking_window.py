"""The one check of a window this service hands on to a booking (AI-GEN-1, AI-COMMIT-2)."""

from datetime import datetime

from herd_common.reservation_window import check_duration, check_start_bounds, window_instant

from app.config import settings

WINDOW_ORDER_DETAIL = "end_time must be after start_time"


def booking_window(
    start_time: datetime, end_time: datetime, now: datetime
) -> tuple[datetime, datetime]:
    """[start_time, end_time) as UTC instants, or ValueError with the refusal sentence.

    What a reservation create refuses for the window alone, in its order and with its
    sentences: a time with no UTC equivalent (no offset is taken as UTC), an end not after
    the start, a start older than `now` minus RESERVATION_START_GRACE_SECONDS or later than
    `now` plus RESERVATION_MAX_START_AHEAD_SECONDS, and a window longer than
    RESERVATION_MAX_DURATION_SECONDS. The checks are `herd_common.reservation_window`'s,
    which reservations' create calls too, with this service's settings, which compose fills
    from the same variables. `POST /generate` and `POST /commit` both call this before they
    read or write anything.
    """
    start = window_instant(start_time, "start_time")
    end = window_instant(end_time, "end_time")
    if end <= start:
        raise ValueError(WINDOW_ORDER_DETAIL)
    check_start_bounds(
        start,
        now,
        grace_seconds=settings.reservation_start_grace_seconds,
        max_start_ahead_seconds=settings.reservation_max_start_ahead_seconds,
    )
    check_duration(start, end, max_duration_seconds=settings.reservation_max_duration_seconds)
    return start, end
