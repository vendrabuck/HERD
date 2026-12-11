"""Reservations' `POST /availability` as the topology generator reads it (issue #1948).

With a window on `POST /generate`, a device is offered to the model and to the
resolver only when reservations answers it free for the whole window, by the same
predicate a reservation create judges (RES-AVAIL-2, RES-CONFLICT-7). The read fails
CLOSED: a transport error, a timeout, any non-2xx but a 400 or a 422, or a body that
does not answer every asked device with a boolean `free` raises
`AvailabilityUnavailableError`, and generation stops with a 503 that says to retry. A
400 or a 422 says the request itself is wrong, which a retry cannot mend, so it raises
`AvailabilityWindowRefusedError` and generation stops with a 422 instead. Neither ever
falls back to the device's status now, which would offer a device a future booking
already holds.
"""

import logging
from datetime import datetime

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

# Reservations' own bound on one request's device_ids (RES-AVAIL-1).
AVAILABILITY_CHUNK = 200

AVAILABILITY_TIMEOUT_SECONDS = 15.0

# The statuses with which reservations says the request itself is wrong (its body
# validation answers 422; 400 is the other client-error status for a malformed
# request). The generate route has already refused every window a create would
# refuse (AI-GEN-1), so one of these means reservations refused a request this
# service took: the two services judge the window by different settings, or the body
# built here fails reservations' request validation (a device id that is not a UUID,
# for one). Asking again cannot help either way.
REQUEST_REFUSED_STATUSES = frozenset({400, 422})


class AvailabilityUnavailableError(Exception):
    """Reservations could not say which devices are free over the window.

    Carries only the exception class and the HTTP status (None when no response
    was read), never the upstream text, whose str() names the internal
    reservations URL. Callers map it to the pinned 503 of AI-GEN-19.
    """

    def __init__(self, error_class: str, status_code: int | None = None) -> None:
        super().__init__(f"availability read failed: {error_class} (status {status_code})")
        self.error_class = error_class
        self.status_code = status_code


class AvailabilityWindowRefusedError(Exception):
    """Reservations refused the availability request itself (a 400 or a 422).

    Carries only the HTTP status, never the upstream text. Not an
    AvailabilityUnavailableError, so no caller that maps that to "retry" catches it
    by accident; callers map it to the pinned 422 of AI-GEN-19.
    """

    def __init__(self, status_code: int) -> None:
        super().__init__(f"availability request refused (status {status_code})")
        self.status_code = status_code


def _unavailable(error_class: str, status_code: int | None = None) -> AvailabilityUnavailableError:
    logger.warning(
        "availability_unavailable",
        extra={"error_class": error_class, "status_code": status_code},
    )
    return AvailabilityUnavailableError(error_class, status_code)


def _free_ids_from(payload: object, asked: list[str], status_code: int) -> set[str]:
    """The asked ids the answer says are free, or raise when the answer is unusable.

    Usable means a JSON object whose `devices` is a list of objects, each with a
    string `device_id` and a boolean `free`, naming every asked id exactly once and
    no other. Anything else is no answer, never a partial one.
    """
    if not isinstance(payload, dict):
        raise _unavailable("UnusableBody", status_code)
    devices = payload.get("devices")
    if not isinstance(devices, list):
        raise _unavailable("UnusableBody", status_code)
    verdicts: dict[str, bool] = {}
    for entry in devices:
        if not isinstance(entry, dict):
            raise _unavailable("UnusableBody", status_code)
        device_id = entry.get("device_id")
        free = entry.get("free")
        if not isinstance(device_id, str) or not isinstance(free, bool) or device_id in verdicts:
            raise _unavailable("UnusableBody", status_code)
        verdicts[device_id] = free
    if set(verdicts) != set(asked):
        raise _unavailable("UnusableBody", status_code)
    return {device_id for device_id, free in verdicts.items() if free}


async def free_device_ids(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    device_ids: list[str],
    start_time: datetime,
    end_time: datetime,
) -> set[str]:
    """Which of `device_ids` (at most AVAILABILITY_CHUNK, distinct) reservations
    answers free for the whole half-open window [start_time, end_time).

    One `POST /availability` with the caller's headers (their JWT, so a non-admin
    is refused a device they cannot see, which fails closed here too).
    """
    if not device_ids:
        return set()
    if len(device_ids) > AVAILABILITY_CHUNK:
        raise ValueError(f"at most {AVAILABILITY_CHUNK} device ids per availability request")
    url = f"{settings.reservations_service_url.rstrip('/')}/availability"
    body = {
        "device_ids": device_ids,
        "start_time": start_time.isoformat(),
        "end_time": end_time.isoformat(),
    }
    try:
        resp = await client.post(
            url, json=body, headers=headers, timeout=AVAILABILITY_TIMEOUT_SECONDS
        )
    except httpx.HTTPError as exc:
        raise _unavailable(type(exc).__name__) from exc
    if resp.status_code in REQUEST_REFUSED_STATUSES:
        logger.warning("availability_request_refused", extra={"status_code": resp.status_code})
        raise AvailabilityWindowRefusedError(resp.status_code)
    if not 200 <= resp.status_code < 300:
        raise _unavailable("HTTPStatusError", resp.status_code)
    try:
        payload = resp.json()
    except ValueError as exc:
        raise _unavailable(type(exc).__name__, resp.status_code) from exc
    return _free_ids_from(payload, device_ids, resp.status_code)
