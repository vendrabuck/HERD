"""The bounds a new reservation's window must meet, one implementation for two services.

Reservations enforces them on create (RES-CREATE-4, RES-CREATE-5, RES-CREATE-19) and
on a PATCH of `end_time` (the duration, RES-PATCH-5); ai-orchestrator refuses a
generate window a create would refuse, with the same sentences, before it reads
anything (AI-GEN-1, issue #1948). Each service passes the values of its own Settings,
which compose fills from the same `RESERVATION_*` variables, so the two cannot judge
one window differently while they read the same environment.

Every argument is an aware datetime; the callers convert request times with
`timeutil.to_utc_instant` first. Each check raises ValueError carrying the refusal
sentence, which reservations' schema validators turn into a validation list and
ai-orchestrator answers as a 422 detail.
"""

from datetime import datetime, timedelta


def start_ahead_text(seconds: int) -> str:
    """RESERVATION_MAX_START_AHEAD_SECONDS as the refusal names it (issue #1556).

    A whole number of days is written in days ("365 days", "1 day"); any other
    value in seconds, the setting's own unit ("90000s").
    """
    days, rest = divmod(seconds, 86400)
    if rest:
        return f"{seconds}s"
    return "1 day" if days == 1 else f"{days} days"


def check_start_bounds(
    start: datetime, now: datetime, *, grace_seconds: int, max_start_ahead_seconds: int
) -> None:
    """Refuse a start older than `now` minus the grace, or later than `now` plus the
    ahead bound (0 disables the ahead bound). Exactly either bound passes; the ahead
    bound is compared in whole microseconds, so one microsecond more fails and no
    timedelta overflows for a bound larger than timedelta can hold.
    """
    if (now - start).total_seconds() > grace_seconds:
        raise ValueError(
            f"start_time is too far in the past (more than {grace_seconds}s before now)"
        )
    ahead = max_start_ahead_seconds
    if ahead and (start - now) // timedelta(microseconds=1) > ahead * 1_000_000:
        raise ValueError(
            f"start_time is too far in the future (more than {start_ahead_text(ahead)} after now)"
        )


def check_duration(start: datetime, end: datetime, *, max_duration_seconds: int) -> None:
    """Refuse a window longer than `max_duration_seconds` (0 disables the cap). A window
    of exactly the cap passes; one second more fails."""
    if max_duration_seconds and (end - start).total_seconds() > max_duration_seconds:
        raise ValueError(f"reservation duration exceeds the maximum of {max_duration_seconds}s")
