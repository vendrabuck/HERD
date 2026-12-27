"""Device types and device names from inventory's internal batch read.

Inventory's internal batch read answers each device's `connection_type`, the type of
its template's driver, or null when the template has no driver (a patch panel). Used by
the sharing chain (BB-SHARE-2) and by path choice inside one fork (BB-PATH-3). Those
reads fail closed. The same read names the devices at the ends of the cables a caller is
answered (TOPO-CONN-15), failing open, for the name only; and the devices of a topology
export (TOPO-BULK-26), failing closed.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass

import httpx
from herd_common.connection_types import connection_type_is_dut
from herd_common.internal_client import InternalTokenAuth, call_service
from herd_common.upstream_body import (
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_uuid_text,
    read_json_body,
)

from app.config import settings

logger = logging.getLogger(__name__)

LAYER_1_SWITCH = "Layer 1 Switch"
LAYER_2_SWITCH = "Layer 2 Switch"

INVENTORY_TIMEOUT_SECONDS = 4.0
# Inventory's DEVICE_BATCH_MAX_IDS: the most ids one internal batch read takes.
INVENTORY_BATCH_MAX_IDS = 500
# The most time naming one page of cables may add to the answer, every batch included.
DEVICE_NAMES_DEADLINE_SECONDS = 4.0
# The most time naming the devices of one topology export may take, every batch included
# (TOPO-BULK-26). At t seconds a batch it holds 20 / t batches: 100,000 devices at 100
# milliseconds each.
EXPORT_NAMES_DEADLINE_SECONDS = 20.0


class DeviceTypesUnavailable(Exception):
    """Inventory gave no usable answer for a set of device types."""


@dataclass(frozen=True)
class CableEnd:
    """What the name read says of one device at the end of a cable."""

    name: str | None
    # True only when the read said so: a kind that is null, unknown, or left out of the
    # answer is False.
    is_dut: bool


async def _read_batch(
    device_ids: list[uuid.UUID], *fields: str
) -> dict[uuid.UUID, dict[str, str | None]]:
    """The `fields` (each a string or null) of each device one batch read returns, by id;
    a field the answer leaves out is left out. Raises ``DeviceTypesUnavailable`` for a
    failed call, a status other than 200, or a body that is not a list of objects each
    with a UUID `id` and a string or null in every one of `fields` it holds."""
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
    answer: dict[uuid.UUID, dict[str, str | None]] = {}
    try:
        for item in read_json_body(resp, expect=list):
            if not isinstance(item, dict) or not is_uuid_text(item.get("id")):
                raise UpstreamBodyUnusable(WRONG_FIELD)
            values = {field: item[field] for field in fields if field in item}
            if any(v is not None and not isinstance(v, str) for v in values.values()):
                raise UpstreamBodyUnusable(WRONG_FIELD)
            answer[uuid.UUID(item["id"])] = values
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
        read = await _read_batch(batch, "connection_type")
        answer.update({d: values.get("connection_type") for d, values in read.items()})
    return answer


async def fetch_device_names(device_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    """The name inventory has now for each device, for a topology export (issue #2442).

    This read asks with the internal token and applies no visibility of its own, so the
    ids must be those of devices the caller may read. A device inventory does not return
    is left out: it no longer exists. Raises ``DeviceTypesUnavailable`` (fail closed) when
    any batch gives no usable answer, one with a device that has no name included, or when
    the batches have not all answered within ``EXPORT_NAMES_DEADLINE_SECONDS``, never the
    names read so far.
    """
    names: dict[uuid.UUID, str] = {}
    try:
        async with asyncio.timeout(EXPORT_NAMES_DEADLINE_SECONDS):
            for batch in _batches(device_ids):
                for device, values in (await _read_batch(batch, "name")).items():
                    name = values.get("name")
                    if not name:
                        raise DeviceTypesUnavailable(WRONG_FIELD)
                    names[device] = name
    except TimeoutError as exc:
        raise DeviceTypesUnavailable(type(exc).__name__) from None
    return names


async def fetch_cable_ends(device_ids: list[uuid.UUID]) -> dict[uuid.UUID, CableEnd]:
    """The name of each device and whether it is a device under test, for the cables a
    caller is being answered.

    The ids must be ends of cables the caller may read, and which of these names the
    caller is answered is `answered_name`'s to say: this read asks with the internal token
    and applies no visibility of its own. Never raises for inventory: a device it does not
    return, and every device of a batch that failed or was not reached within
    ``DEVICE_NAMES_DEADLINE_SECONDS``, is left out, so a cable is answered without a name
    rather than not at all.
    """
    ends: dict[uuid.UUID, CableEnd] = {}
    try:
        async with asyncio.timeout(DEVICE_NAMES_DEADLINE_SECONDS):
            for batch in _batches(device_ids):
                read = await _read_batch(batch, "name", "connection_type")
                for device, values in read.items():
                    is_dut = connection_type_is_dut(values.get("connection_type"))
                    ends[device] = CableEnd(values.get("name"), is_dut)
    except (DeviceTypesUnavailable, TimeoutError) as exc:
        reason = str(exc) or type(exc).__name__
        logger.warning("cable_device_names_unavailable", extra={"reason": reason})
    return ends


def answered_name(
    end: CableEnd | None, end_visible: bool, other: CableEnd | None, other_visible: bool
) -> str | None:
    """The name of one end of a cable as its caller is answered it, or None (issue #2154,
    owner decision 2026-12-22): the ONE rule of which names the cable list gives.

    A device the caller may read is always named. One they may not read is named only when
    the cable's other end is a device under test they may read (`connection_type_is_dut`).
    From any other end (a switch, a dynamic instance, a device with no driver, or one whose
    kind is unknown or was not read) a hidden device stays unnamed.
    """
    if end is None:
        return None
    if end_visible or (other_visible and other is not None and other.is_dut):
        return end.name
    return None
