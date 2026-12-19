"""Switch names for the wiring status answer (issue #2139, WIRE-STATUS-11).

The Wiring tab heads each row with the switch the row is on. The row carries the
switch's id, and the name sources a non-admin may read in the browser hold no switch
(inventory's device list gives a non-admin visible DUTs only), so the name travels
with the status answer: `internal_wiring_status` asks inventory for the names of the
switches its rows name, in ONE `POST /internal/devices/batch` per status read (more
than `INVENTORY_BATCH_MAX_IDS` switches are asked in batches of that size, one after
another), and puts each name on its rows as `switch_name`.

The read fails OPEN, by decision (WIRE-STATUS-12): a name is a label, not a fact any
decision rests on, and the status read is how a user sees what their wiring is doing,
so a name that cannot be had must not cost them the rows. A missing internal token, a
transport error, a status other than 200, a body that is not a list of objects each
with a UUID `id` and a non-empty string `name`, or no answer within
`SWITCH_NAMES_DEADLINE_SECONDS` gives no names at all (every row's `switch_name` is
null), with one WARNING that names the failure by status, reason code, or exception
class, never by body text. A device inventory does not return (deleted since), or
whose name is only white space, gets no name; any other name is passed on unchanged.
Only the name is read; nothing else about a device reaches the answer.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterable

import httpx
from herd_common.internal_client import InternalTokenAuth, call_service
from herd_common.upstream_body import WRONG_FIELD, UpstreamBodyUnusable, read_json_body

from app.config import settings

logger = logging.getLogger(__name__)

# The most ids one request to inventory's internal batch read names: its own cap
# (inventory's DEVICE_BATCH_MAX_IDS), which cabling's device_types read mirrors too.
INVENTORY_BATCH_MAX_IDS = 500

# The total time the name read may take, every batch included, connect to last byte.
# A constant by decision, not a setting: the status read is polled every 4 seconds
# while wiring is in flight, so a slow inventory must not hold each poll for long.
SWITCH_NAMES_DEADLINE_SECONDS = 5.0

_MISSING_TOKEN = "internal_api_token not configured; switch names not read"


class _NamesUnavailable(Exception):
    """The name read got no usable answer; `args[0]` is a fixed reason, never body text."""


def _names_from_body(resp: httpx.Response) -> dict[uuid.UUID, str]:
    """Each returned device's name by id, or `_NamesUnavailable` for a body that is
    not a list of objects with a UUID `id` and a non-empty string `name`."""
    try:
        items = read_json_body(resp, expect=list)
        names: dict[uuid.UUID, str] = {}
        for item in items:
            if not isinstance(item, dict):
                raise UpstreamBodyUnusable(WRONG_FIELD)
            name = item.get("name")
            if not isinstance(name, str) or not name or not isinstance(item.get("id"), str):
                raise UpstreamBodyUnusable(WRONG_FIELD)
            try:
                device_id = uuid.UUID(item["id"])
            except ValueError:
                raise UpstreamBodyUnusable(WRONG_FIELD) from None
            if not name.strip():
                # Inventory may hold a name of only white space (its DeviceName has a
                # minimum length and no strip); it would head the row with nothing, so
                # that device gets no name, as one deleted since does. A real name is
                # kept exactly as inventory holds it.
                continue
            names[device_id] = name
    except UpstreamBodyUnusable as exc:
        raise _NamesUnavailable(exc.reason) from None
    return names


async def _read_batches(asked: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    names: dict[uuid.UUID, str] = {}
    for start in range(0, len(asked), INVENTORY_BATCH_MAX_IDS):
        batch = asked[start : start + INVENTORY_BATCH_MAX_IDS]
        resp = await call_service(
            settings.inventory_service_url,
            "POST",
            "/internal/devices/batch",
            json_body={"device_ids": [str(d) for d in batch]},
            timeout=SWITCH_NAMES_DEADLINE_SECONDS,
            auth=InternalTokenAuth(
                token=settings.internal_api_token, missing_token_message=_MISSING_TOKEN
            ),
        )
        if resp.status_code != 200:
            raise _NamesUnavailable(f"status {resp.status_code}")
        names.update(_names_from_body(resp))
    return names


async def fetch_device_names(device_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, str]:
    """The names of `device_ids` that inventory returns, keyed by id; never raises.

    No ids asks nothing. Any failure (see the module docstring) returns an empty map
    and logs one WARNING with `action` `wiring_switch_names_unavailable`.
    """
    asked = list(dict.fromkeys(device_ids))
    if not asked:
        return {}
    try:
        async with asyncio.timeout(SWITCH_NAMES_DEADLINE_SECONDS):
            names = await _read_batches(asked)
    except _NamesUnavailable as exc:
        reason = exc.args[0]
    except (httpx.HTTPError, RuntimeError, TimeoutError) as exc:
        reason = type(exc).__name__
    else:
        asked_set = set(asked)
        return {device_id: name for device_id, name in names.items() if device_id in asked_set}
    logger.warning(
        "switch names for the wiring status were not read (%s); rows answer without them",
        reason,
        extra={"action": "wiring_switch_names_unavailable", "reason": reason},
    )
    return {}
