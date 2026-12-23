"""Device types and device names from inventory's internal batch read.

Inventory's internal batch read answers each device's `connection_type`, the type of
its template's driver, or null when the template has no driver (a patch panel). Used by
the sharing chain (BB-SHARE-2) and by path choice inside one fork (BB-PATH-3). Those
reads fail closed. The same read names the devices at the ends of the cables a caller is
answered (TOPO-CONN-15); that one fails open, for the name only.
"""

from __future__ import annotations

import asyncio
import logging
import uuid

import httpx
from herd_common.internal_client import InternalTokenAuth, call_service
from herd_common.upstream_body import WRONG_FIELD, UpstreamBodyUnusable, read_json_body

from app.config import settings

logger = logging.getLogger(__name__)

LAYER_1_SWITCH = "Layer 1 Switch"
LAYER_2_SWITCH = "Layer 2 Switch"

INVENTORY_TIMEOUT_SECONDS = 4.0
# Inventory's DEVICE_BATCH_MAX_IDS: the most ids one internal batch read takes.
INVENTORY_BATCH_MAX_IDS = 500
# The most time naming one page of cables may add to the answer, every batch included.
DEVICE_NAMES_DEADLINE_SECONDS = 4.0


class DeviceTypesUnavailable(Exception):
    """Inventory gave no usable answer for a set of device types."""


async def _read_batch(device_ids: list[uuid.UUID], field: str) -> dict[uuid.UUID, str | None]:
    """`field` (a string or null) of each device one batch read returns, by id. Raises
    ``DeviceTypesUnavailable`` for a failed call, a status other than 200, or a body that
    is not a list of objects each with a UUID `id` and a string or null `field`."""
    try:
        resp = await call_service(
            settings.inventory_service_url,
            "POST",
            "/internal/devices/batch",
            json_body={"device_ids": [str(d) for d in device_ids]},
            timeout=INVENTORY_TIMEOUT_SECONDS,
            auth=InternalTokenAuth(token=settings.internal_api_token),
        )
    except (httpx.HTTPError, RuntimeError) as exc:
        raise DeviceTypesUnavailable(type(exc).__name__) from None
    if resp.status_code != 200:
        raise DeviceTypesUnavailable(f"status {resp.status_code}")
    answer: dict[uuid.UUID, str | None] = {}
    try:
        for item in read_json_body(resp, expect=list):
            if not isinstance(item, dict) or "id" not in item:
                raise UpstreamBodyUnusable(WRONG_FIELD)
            value = item.get(field)
            if value is not None and not isinstance(value, str):
                raise UpstreamBodyUnusable(WRONG_FIELD)
            try:
                answer[uuid.UUID(str(item["id"]))] = value
            except ValueError:
                raise UpstreamBodyUnusable(WRONG_FIELD) from None
    except UpstreamBodyUnusable as exc:
        raise DeviceTypesUnavailable(exc.reason) from None
    return answer


def _batches(device_ids: list[uuid.UUID]) -> list[list[uuid.UUID]]:
    return [
        device_ids[start : start + INVENTORY_BATCH_MAX_IDS]
        for start in range(0, len(device_ids), INVENTORY_BATCH_MAX_IDS)
    ]


async def fetch_device_types(device_ids: list[uuid.UUID]) -> dict[uuid.UUID, str | None]:
    """`connection_type` per device from inventory's internal batch read.

    A device inventory does not return is left out of the answer. More ids than one
    batch takes are asked in batches of ``INVENTORY_BATCH_MAX_IDS``, one after
    another. Any batch that gives no usable answer raises ``DeviceTypesUnavailable``
    (fail closed).
    """
    answer: dict[uuid.UUID, str | None] = {}
    for batch in _batches(device_ids):
        answer.update(await _read_batch(batch, "connection_type"))
    return answer


async def fetch_device_names(device_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    """The name of each device, for the cables a caller is being answered.

    The ids must be ends of cables the caller may read: this read asks with the internal
    token and applies no visibility of its own. Never raises for inventory: a device it
    does not return, and every device of a batch that failed or was not reached within
    ``DEVICE_NAMES_DEADLINE_SECONDS``, is left out, so a cable is answered without a name
    rather than not at all.
    """
    names: dict[uuid.UUID, str] = {}
    try:
        async with asyncio.timeout(DEVICE_NAMES_DEADLINE_SECONDS):
            for batch in _batches(device_ids):
                read = await _read_batch(batch, "name")
                names.update({d: name for d, name in read.items() if name is not None})
    except (DeviceTypesUnavailable, TimeoutError) as exc:
        reason = str(exc) or type(exc).__name__
        logger.warning("cable_device_names_unavailable", extra={"reason": reason})
    return names
