"""What inventory says about devices the health poller holds rows of: which do not exist
(issue #2134, OPS-POLL-15), and the poll interval of each that does (issue #2216,
OPS-POLL-4). One request says both.

The health poller removes a device's health row when the device is gone, so it needs
an answer that can mean nothing else. A 404 on the single read
(`GET /devices/{device_id}/internal`, `execution_service.fetch_device`) is not one: a
server that does not have the route, and a gateway in front of it, answer 404 too, and
only the wording of the body differs. Inventory's `POST /internal/devices/batch` says
it in the structure of its answer: a 200 whose list leaves out an id that was asked.
That read is guarded by the internal token and applies no visibility filter, inventory
deletes a device's row for good (it has no soft delete and no restore of a deleted
device), and an id is generated once and never given to another device, so an id left
out names a deleted device.

The read fails CLOSED: with no internal token, on a transport error, a status other
than 200, a body that is not a list of objects each with the UUID `id` of a device that
was asked about, or no complete answer within `DEVICE_ABSENCE_DEADLINE_SECONDS`, no
device is called absent, with one WARNING that names the failure by status, reason
code, or exception class, never by body text. No interval is given then either.

The interval of an entry is handed on as inventory wrote it: whether it can be used is
the scheduler's question, asked by the test it puts to a registry row. An unusable one
says nothing about which devices exist, so it voids no absence. An inventory that
predates the field leaves it out, and so does this answer.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field

from herd_common.internal_client import InternalTokenAuth, call_service
from herd_common.upstream_body import WRONG_FIELD, UpstreamBodyUnusable, read_json_body

from app.config import settings
from app.services.device_names import INVENTORY_BATCH_MAX_IDS

logger = logging.getLogger(__name__)

# The total time one question may take, every batch included, connect to last byte: the
# 10 seconds of the poller's other inventory reads.
DEVICE_ABSENCE_DEADLINE_SECONDS = 10.0


# The entry's field that holds the device's poll interval, null for a device with none.
INTERVAL_FIELD = "resolved_poll_interval_seconds"


@dataclass
class DevicesAnswer:
    """`absent` names no device; `intervals` maps a device that exists to its entry's
    `INTERVAL_FIELD`, unchecked, and leaves out a device whose entry lacks the field."""

    absent: set[uuid.UUID] = field(default_factory=set)
    intervals: dict[uuid.UUID, object] = field(default_factory=dict)


class _AbsenceUnknown(Exception):
    """Inventory gave no usable answer; `args[0]` is a fixed reason, never body text."""


async def _ask_batch(batch: list[uuid.UUID]) -> DevicesAnswer:
    resp = await call_service(
        settings.inventory_service_url,
        "POST",
        "/internal/devices/batch",
        json_body={"device_ids": [str(d) for d in batch]},
        timeout=DEVICE_ABSENCE_DEADLINE_SECONDS,
        auth=InternalTokenAuth(token=settings.internal_api_token),
    )
    if resp.status_code != 200:
        raise _AbsenceUnknown(f"status {resp.status_code}")
    asked = set(batch)
    present: set[uuid.UUID] = set()
    intervals: dict[uuid.UUID, object] = {}
    try:
        for item in read_json_body(resp, expect=list):
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                raise UpstreamBodyUnusable(WRONG_FIELD)
            try:
                device_id = uuid.UUID(item["id"])
            except ValueError:
                raise UpstreamBodyUnusable(WRONG_FIELD) from None
            if device_id not in asked:
                raise UpstreamBodyUnusable(WRONG_FIELD)
            present.add(device_id)
            if INTERVAL_FIELD in item:
                intervals[device_id] = item[INTERVAL_FIELD]
    except UpstreamBodyUnusable as exc:
        raise _AbsenceUnknown(exc.reason) from None
    return DevicesAnswer(absent=asked - present, intervals=intervals)


async def ask_inventory_about(device_ids: Iterable[uuid.UUID]) -> DevicesAnswer:
    """Which of `device_ids` name no device, and the interval of each other; never raises.

    No ids asks nothing. Any failure (see the module docstring) gives an empty answer and
    logs one WARNING with `action` `device_absence_unknown`.
    """
    asked = list(dict.fromkeys(device_ids))
    answer = DevicesAnswer()
    try:
        async with asyncio.timeout(DEVICE_ABSENCE_DEADLINE_SECONDS):
            for start in range(0, len(asked), INVENTORY_BATCH_MAX_IDS):
                part = await _ask_batch(asked[start : start + INVENTORY_BATCH_MAX_IDS])
                answer.absent |= part.absent
                answer.intervals |= part.intervals
        return answer
    except _AbsenceUnknown as exc:
        reason = exc.args[0]
    except Exception as exc:
        reason = type(exc).__name__
    logger.warning(
        "inventory did not say whether %d device(s) exist (%s); no health row is removed",
        len(asked),
        reason,
        extra={"action": "device_absence_unknown", "reason": reason},
    )
    return DevicesAnswer()


async def devices_absent_from_inventory(device_ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
    """The ids of `device_ids` that inventory says name no device; never raises."""
    return (await ask_inventory_about(device_ids)).absent
