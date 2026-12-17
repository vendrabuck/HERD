"""Device types from inventory, for the rules that depend on what a device is.

Inventory's internal batch read answers each device's `connection_type`, the type of
its template's driver, or null when the template has no driver (a patch panel). Used by
the sharing chain (BB-SHARE-2) and by path choice inside one fork (BB-PATH-3).
"""

from __future__ import annotations

import uuid

import httpx
from herd_common.internal_client import InternalTokenAuth, call_service
from herd_common.upstream_body import WRONG_FIELD, UpstreamBodyUnusable, read_json_body

from app.config import settings

LAYER_1_SWITCH = "Layer 1 Switch"
LAYER_2_SWITCH = "Layer 2 Switch"

INVENTORY_TIMEOUT_SECONDS = 4.0
# Inventory's DEVICE_BATCH_MAX_IDS: the most ids one internal batch read takes.
INVENTORY_BATCH_MAX_IDS = 500


class DeviceTypesUnavailable(Exception):
    """Inventory gave no usable answer for a set of device types."""


async def fetch_device_types(device_ids: list[uuid.UUID]) -> dict[uuid.UUID, str | None]:
    """`connection_type` per device from inventory's internal batch read.

    A device inventory does not return is left out of the answer. More ids than one
    batch takes are asked in batches of ``INVENTORY_BATCH_MAX_IDS``, one after
    another. A failed call, a status other than 200, or a body that is not a list of
    objects each with a UUID `id` and a string or null `connection_type` raises
    ``DeviceTypesUnavailable`` (fail closed).
    """
    if not device_ids:
        return {}
    if len(device_ids) > INVENTORY_BATCH_MAX_IDS:
        answer: dict[uuid.UUID, str | None] = {}
        for start in range(0, len(device_ids), INVENTORY_BATCH_MAX_IDS):
            answer.update(
                await fetch_device_types(device_ids[start : start + INVENTORY_BATCH_MAX_IDS])
            )
        return answer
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
            connection_type = item.get("connection_type")
            if connection_type is not None and not isinstance(connection_type, str):
                raise UpstreamBodyUnusable(WRONG_FIELD)
            try:
                answer[uuid.UUID(str(item["id"]))] = connection_type
            except ValueError:
                raise UpstreamBodyUnusable(WRONG_FIELD) from None
    except UpstreamBodyUnusable as exc:
        raise DeviceTypesUnavailable(exc.reason) from None
    return answer
