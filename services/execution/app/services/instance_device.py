"""How a dynamic instance's teardown learns of its inventory device (DYN-DESTROY-18, issue
#2674).

The create names the device on its ledger row as soon as inventory has answered
(`dynamic_instance_service.record_device`). A create that stops before that, its process
killed or its answer lost, leaves a row that names none while inventory may hold one, or may
be about to store one. So a teardown never takes "no device on the row" for "no device": it
closes the request in inventory, which answers the device the request has and from then on
stores none for it (INV-DYN-16), and names what it finds on the row before it destroys
anything. From there on the row says what is still owed, wherever the teardown stops.

Only inventory's own 200 answer about this request is read as "no device". Every other
answer, a 404 included (an inventory without the route), and no answer raise
TransientUpstreamError: the event is nacked and the row stays as it is.
"""

import asyncio
import logging
import uuid

import httpx
from herd_common.upstream_body import (
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_uuid_text,
    read_json_body,
)

from app.config import settings
from app.models.dynamic_instance import DynamicInstance
from app.services.dynamic_instance_service import (
    LIVE_STATUSES,
    get_by_request_id,
    record_device,
)
from app.services.wiring.upstream import INTERNAL_READ_DEADLINE_SECONDS, TransientUpstreamError

logger = logging.getLogger(__name__)


class InstanceRequestClosed(Exception):
    """Inventory stores no device for the request any more: its teardown has begun."""


async def close_instance_request(client, request_id) -> str | None:
    """Close the request in inventory and answer the id of the device it has, or None."""
    what = f"close instance request {request_id}"
    url = f"{settings.inventory_service_url}/devices/internal/requests/{request_id}/close"
    try:
        async with asyncio.timeout(INTERNAL_READ_DEADLINE_SECONDS):
            resp = await client.post(
                url, headers={"X-Internal-Token": settings.internal_api_token}, timeout=10.0
            )
    except (httpx.HTTPError, TimeoutError) as exc:
        raise TransientUpstreamError(f"{what}: transport error: {type(exc).__name__}") from exc
    if resp.status_code != 200:
        raise TransientUpstreamError(f"{what}: upstream {resp.status_code}")
    try:
        return _device_answered(read_json_body(resp, expect=dict), request_id)
    except UpstreamBodyUnusable as exc:
        raise TransientUpstreamError(
            f"{what}: upstream answered with a malformed body ({exc.reason})"
        ) from None


def _device_answered(body: dict, request_id) -> str | None:
    """The `device_id` of an answer about this request; anything else is unusable."""
    device_id = body.get("device_id", "")
    about = body.get("request_id")
    if not is_uuid_text(about) or uuid.UUID(about) != uuid.UUID(str(request_id)):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    if device_id is not None and not is_uuid_text(device_id):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    return device_id


async def live_row(request_id, get_db_session) -> DynamicInstance | None:
    """The request's row as it is now, or None when it is gone or DESTROYED."""
    async with get_db_session() as db:
        row = await get_by_request_id(db, request_id)
    return row if row is not None and row.status in LIVE_STATUSES else None


async def name_unrecorded_device(row, client, get_db_session) -> bool:
    """Close the row's request and write the device it has on the row. False when it has
    none: the row is then left as it is."""
    device_id = await close_instance_request(client, row.request_id)
    if device_id is None:
        return False
    async with get_db_session() as db:
        recorded = await record_device(db, row.request_id, device_id)
    logger.warning(
        "The ledger row of request %s did not name its device %s; %s",
        row.request_id,
        device_id,
        "it does now" if recorded else "the row is no longer live",
        extra={
            "action": "dynamic_instance_unrecorded_device",
            "request_id": str(row.request_id),
            "reservation_id": str(row.reservation_id),
            "device_id": device_id,
            "recorded": recorded,
        },
    )
    return True


async def row_naming_its_device(row, client, get_db_session) -> DynamicInstance | None:
    """The live row, naming the device its request has if it has one; None when the row is
    no longer live. A row that names a device is answered as given, with no call."""
    if row.device_id is not None or not await name_unrecorded_device(row, client, get_db_session):
        return row
    return await live_row(row.request_id, get_db_session)
