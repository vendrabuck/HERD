import logging
import uuid
from datetime import datetime

from herd_common.timeutil import to_utc_instant

from app.models.notification import Notification
from app.services.dispatchers.base import DispatchMessage
from app.services.health_recipients import resolve_health_recipients

logger = logging.getLogger(__name__)


def _format_end_time(end_time: object) -> str:
    """Render an event's ISO 8601 end time as the UTC instant it names (issue #1564).

    An aware value is converted to UTC before formatting, so the label is true
    whatever offset the event carried; a naive one is taken as UTC, never as the
    host's local zone. Seconds and fractions are dropped, not rounded. A missing,
    empty, or non-string value renders as ``unknown end``; a non-empty string that
    does not parse, or whose instant has no UTC equivalent, is returned unchanged.
    Nothing raises, so a bad value never fails the consumer's message.
    """
    if not end_time or not isinstance(end_time, str):
        return "unknown end"
    try:
        dt = datetime.fromisoformat(end_time.replace("Z", "+00:00"))
        return to_utc_instant(dt).strftime("%Y-%m-%d %H:%M UTC")
    except (ValueError, OverflowError):
        return end_time


def _device_summary(device_ids) -> str:
    count = len(device_ids or [])
    if count == 0:
        return "no devices"
    if count == 1:
        return "1 device"
    return f"{count} devices"


def _render_created(event: dict) -> tuple[str, str]:
    title = "Reservation confirmed"
    body = (
        f"Reservation for {_device_summary(event.get('device_ids'))} is active "
        f"until {_format_end_time(event.get('end_time'))}."
    )
    return title, body


def _end_time_changed(event: dict) -> bool:
    """Whether a reservation.updated event actually moved the end time.

    The producer sets an explicit ``end_time_changed`` flag and only carries a
    non-null ``end_time`` when it changed. Older payloads lack the flag, so fall
    back to the presence of ``end_time`` for backward compatibility.
    """
    if "end_time_changed" in event:
        return bool(event["end_time_changed"])
    return bool(event.get("end_time"))


def _render_updated(event: dict) -> tuple[str, str]:
    added = event.get("added_device_ids") or []
    removed = event.get("removed_device_ids") or []
    parts: list[str] = []
    if added:
        parts.append(f"added {len(added)}")
    if removed:
        parts.append(f"removed {len(removed)}")
    if _end_time_changed(event):
        parts.append(f"ends {_format_end_time(event.get('end_time'))}")
    body = "Reservation updated: " + (", ".join(parts) if parts else "details changed.")
    return "Reservation updated", body


def _render_cancelled(event: dict) -> tuple[str, str]:
    return (
        "Reservation cancelled",
        f"Reservation for {_device_summary(event.get('device_ids'))} was cancelled.",
    )


def _render_completed(event: dict) -> tuple[str, str]:
    return (
        "Reservation completed",
        f"Reservation for {_device_summary(event.get('device_ids'))} has ended.",
    )


def _reservation_label(event: dict) -> str:
    """Name a reservation by the first eight characters of its id.

    The frontend shows reservation ids in the same short form, so the owner can
    match the notification to the row in the Reservations list.
    """
    raw = event.get("reservation_id")
    if not raw:
        return "Reservation"
    return f"Reservation {str(raw)[:8]}"


def _render_failed(event: dict) -> tuple[str, str]:
    """Issue #1077: tell the owner a reservation failed.

    The payload carries no failure reason by design, and the text is built only
    from the reservation id and the device count, so no upstream error text can
    reach any channel.
    """
    return (
        "Reservation failed",
        f"{_reservation_label(event)} for {_device_summary(event.get('device_ids'))} failed.",
    )


# The cause each fixed reason of reservation.wiring_refused names (RES-FORK-23), the
# same causes the reservation's Wiring tab gives. A reason not listed reads as `other`.
_WIRING_REFUSAL_CAUSES = {
    "port_claimed": "a port it needs is in use by another active booking.",
    "device_not_in_reservation": "its topology uses a device that is not in the reservation.",
    "other": "its topology could not be wired as drawn.",
}
WIRING_REFUSED_TITLE = "Wiring not set up"
# What a refusal the sweep retries says next (RES-FORK-23): the retry, what happens
# once the ports are free (the wiring_unblocked message below), and that the owner has
# nothing to do. No promise of when.
WIRING_RETRYING_TEXT = (
    "HERD keeps trying in the background. When the ports it needs are free, HERD "
    "starts setting up its wiring by itself and tells you. You have nothing to do."
)
WIRING_UNBLOCKED_TITLE = "Wiring no longer blocked"


def _render_wiring_refused(event: dict) -> tuple[str, str]:
    """Tell the owner their ACTIVE reservation's wiring was refused (RES-FORK-23).

    Built only from the reservation's short id, the payload's fixed `reason` (one of
    the three causes; any other value, a non-string included, reads as `other`), and
    `retrying`, which says HERD keeps trying, and what happens once the ports are
    free, only for a port claim whose `retrying` is the JSON boolean true, so no port,
    device, other booking, or upstream text can reach any channel.
    """
    reason = event.get("reason")
    if not isinstance(reason, str) or reason not in _WIRING_REFUSAL_CAUSES:
        reason = "other"
    after = (
        WIRING_RETRYING_TEXT
        if reason == "port_claimed" and event.get("retrying") is True
        else "Open its Wiring tab to see what to do."
    )
    cause = _WIRING_REFUSAL_CAUSES[reason]
    return (
        WIRING_REFUSED_TITLE,
        f"{_reservation_label(event)} is active, but its wiring was not set up: {cause} {after}",
    )


def _render_wiring_unblocked(event: dict) -> tuple[str, str]:
    """Tell the owner a stored wiring refusal was cleared because cabling's fork now
    exists (RES-FORK-25). That is the moment HERD starts building the wiring, not the
    moment it is built, so the text never says the wiring is set up. It is true for
    every reason the refusal had, so it names none. Built only from the reservation's
    short id: no port, device, other booking, or upstream text can reach any channel.
    """
    return (
        WIRING_UNBLOCKED_TITLE,
        f"{_reservation_label(event)} is no longer blocked: HERD is now setting up its "
        "wiring. Its Wiring tab shows the progress.",
    )


def _render_expiring_soon(event: dict) -> tuple[str, str]:
    return (
        "Reservation expiring soon",
        (
            f"Reservation for {_device_summary(event.get('device_ids'))} ends at "
            f"{_format_end_time(event.get('end_time'))}."
        ),
    )


# The width of `notifications.title`, read from the model, and the marker that ends a
# device name cut to fit it (issue #1822).
TITLE_MAX_LENGTH: int = Notification.__table__.c.title.type.length
CUT_NAME_MARKER = "..."


def _health_title(name: str, verb: str) -> str:
    """`Device <name> <verb>`, at most TITLE_MAX_LENGTH characters (issue #1822).

    Inventory holds a device name to 255 characters and the title column to 256, so
    the name alone could fill it. A name that does not fit beside the fixed text is cut
    to the longest prefix that does with CUT_NAME_MARKER after it, so the title is
    exactly TITLE_MAX_LENGTH characters; a name that fits is kept whole. Length is
    counted in characters (code points), as PostgreSQL counts a `varchar(n)`, so a cut
    never splits a character, a non-BMP one included.
    """
    fixed = len("Device ") + len(" ") + len(verb)
    budget = TITLE_MAX_LENGTH - fixed
    if len(name) > budget:
        name = name[: budget - len(CUT_NAME_MARKER)] + CUT_NAME_MARKER
    return f"Device {name} {verb}"


def _render_health_transition(event: dict) -> tuple[str, str]:
    name = str(event.get("device_name") or "device")
    new_status = event.get("new_status", "UNKNOWN")
    if event.get("transition_kind") == "recovery":
        return (
            _health_title(name, "recovered"),
            f"{name} returned to {new_status} after a health failure.",
        )
    fails = event.get("consecutive_failures", "?")
    return (
        _health_title(name, "unhealthy"),
        f"{name} is now {new_status} after {fails} consecutive failed health checks.",
    )


_RENDERERS = {
    "reservation.created": _render_created,
    "reservation.updated": _render_updated,
    "reservation.cancelled": _render_cancelled,
    "reservation.completed": _render_completed,
    "reservation.failed": _render_failed,
    "reservation.expiring_soon": _render_expiring_soon,
    "reservation.wiring_refused": _render_wiring_refused,
    "reservation.wiring_unblocked": _render_wiring_unblocked,
    "device.health_transition": _render_health_transition,
}


def _should_emit_update(event: dict) -> bool:
    if event.get("added_device_ids") or event.get("removed_device_ids"):
        return True
    if _end_time_changed(event):
        return True
    return False


async def _build_health_messages(event: dict) -> list[DispatchMessage]:
    """Fan out a device.health_transition event to admins + active holders.

    Returns zero messages if no recipients could be resolved (e.g. auth
    and reservations both unreachable). Each recipient gets one message.
    """
    raw_device_id = event.get("device_id")
    if not raw_device_id:
        logger.warning(
            "device.health_transition event missing device_id; skipping",
            extra={"action": "health_event_no_device_id"},
        )
        return []
    try:
        device_id = uuid.UUID(str(raw_device_id))
    except (ValueError, TypeError):
        logger.warning(
            "device.health_transition event has invalid device_id; skipping",
            extra={"action": "health_event_invalid_device_id"},
        )
        return []

    recipients = await resolve_health_recipients(device_id)
    if not recipients:
        return []

    title, body = _render_health_transition(event)
    return [
        DispatchMessage(
            user_id=uid,
            event_type="device.health_transition",
            title=title,
            body=body,
            data=dict(event),
        )
        for uid in recipients
    ]


async def build_messages(event: dict) -> list[DispatchMessage]:
    """Map an event into zero or more DispatchMessage records.

    Reservation events route to a single recipient (the owner). Device
    health transitions fan out to admins + active reservation holders;
    see `_build_health_messages`.
    """
    event_type = event.get("event")
    if event_type == "device.health_transition":
        return await _build_health_messages(event)

    renderer = _RENDERERS.get(event_type)
    if renderer is None:
        logger.debug("No renderer for event %s; skipping", event_type)
        return []

    if event_type == "reservation.updated" and not _should_emit_update(event):
        return []

    raw_user_id = event.get("user_id")
    if not raw_user_id:
        return []
    try:
        user_id = uuid.UUID(str(raw_user_id))
    except (ValueError, TypeError):
        logger.warning(
            "Invalid user_id in event; skipping",
            extra={"action": "event_invalid_user_id", "event": event_type},
        )
        return []

    title, body = renderer(event)
    return [
        DispatchMessage(
            user_id=user_id,
            event_type=event_type,
            title=title,
            body=body,
            data=dict(event),
        )
    ]
