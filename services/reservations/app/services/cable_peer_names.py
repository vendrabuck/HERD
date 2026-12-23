"""The names of the switches at the far end of a reservation device's cables (issue #2141).

The reservation dialog's Inventory tab lists the reservation's devices and, for an
expanded one, the device at the far end of each of its cables. A regular user's name
sources (inventory's device list and batch read) name only devices they may read
(INV-VIS-4, INV-BATCH-4), and the far end of a DUT's cable is usually a switch they may
not read, so the tab would have no name for it. The decision issue #2139 made for the
Wiring tab's switches holds here too: the reservation's owner (or an admin) reads that
switch's NAME, and nothing else about it, through an answer scoped to one device of
their reservation while the reservation holds its devices (RES-VIEW-9; the route
checks the status). Device visibility itself does not change.

The answer is built from two reads, in this order:

1. cabling's `GET /connections?device_id=<id>` with the CALLER's own bearer token,
   every page of `CONNECTIONS_PAGE_SIZE`: the cables the tab's own read shows the caller,
   with the far ends it already shows them by id (for a non-admin, cabling returns a
   cable only when at least one end is visible to them, and fails closed when it
   cannot tell, issue #719).
2. inventory's `POST /internal/devices/batch` with the internal token, for those far
   ends, at most `INVENTORY_BATCH_MAX_IDS` a request; only `id`, `name`, and
   `connection_type` are read. Only a far end whose connection type is a switch's
   (`herd_common.connection_types.connection_type_is_switch`) is named; any other far
   end, one whose `connection_type` is null (no driver), and one whose
   `connection_type` is missing or not a string are left out.

Fails CLOSED: a missing internal token, a transport error, a status other than 200, a
body that is not the shape named below, or both reads not done within
`PEER_NAMES_DEADLINE_SECONDS` raises `UpstreamUnavailable` with fixed wording, which the
route answers as 503; the tab then shows its words for a name it does not have. A far
end inventory does not return (deleted since) is left out; a name is passed on exactly
as inventory holds it, white space included, and the tab decides how to show it.
"""

from __future__ import annotations

import asyncio
import uuid

import httpx
from herd_common.connection_types import connection_type_is_switch
from herd_common.internal_client import ForwardedAuth, InternalTokenAuth, call_service
from herd_common.upstream_body import (
    UpstreamBodyUnusable,
    is_page_total,
    list_walk_pages,
    read_json_body,
)

from app.config import settings
from app.services.upstream_failure import UpstreamUnavailable, answered, unreachable

# The page size of the connections read: cabling's own cap for `limit`.
CONNECTIONS_PAGE_SIZE = 500

# The most ids one request to inventory's internal batch read names: its own cap
# (inventory's DEVICE_BATCH_MAX_IDS).
INVENTORY_BATCH_MAX_IDS = 500

# The total time both reads may take, every page and batch included.
PEER_NAMES_DEADLINE_SECONDS = 10.0

CONNECTIONS_CALL = "cabling GET /connections"
NAMES_CALL = "inventory POST /internal/devices/batch"
PEER_NAMES_DEADLINE_PASSED = "Cable peer names were not read in time"
_MISSING_TOKEN = "internal_api_token not configured; cable peer names not read"


def _unusable(call: str) -> UpstreamUnavailable:
    return UpstreamUnavailable(f"{call} answered a body that could not be read")


def _uuid(value: object) -> uuid.UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _page_far_ends(
    resp: httpx.Response, device_id: uuid.UUID
) -> tuple[list[uuid.UUID], list[uuid.UUID], int]:
    """The far ends of one page of cables, the ids of the page's cables, and the total.

    The body must be an object with an `items` list of objects, each with UUID `id`,
    `device_a_id`, and `device_b_id`, and a `total` that is a non-negative JSON integer
    (`is_page_total`). A cable with the device on both ends (a loopback) has no far end
    of another device and adds nothing.
    """
    try:
        data = read_json_body(resp, expect=dict)
    except UpstreamBodyUnusable:
        raise _unusable(CONNECTIONS_CALL) from None
    items = data.get("items")
    total = data.get("total")
    if not isinstance(items, list) or not is_page_total(total):
        raise _unusable(CONNECTIONS_CALL)
    far: list[uuid.UUID] = []
    cables: list[uuid.UUID] = []
    for item in items:
        if not isinstance(item, dict):
            raise _unusable(CONNECTIONS_CALL)
        cable = _uuid(item.get("id"))
        a = _uuid(item.get("device_a_id"))
        b = _uuid(item.get("device_b_id"))
        if cable is None or a is None or b is None:
            raise _unusable(CONNECTIONS_CALL)
        cables.append(cable)
        if a == device_id and b != device_id:
            far.append(b)
        elif b == device_id and a != device_id:
            far.append(a)
    return far, cables, total


async def _far_ends(device_id: uuid.UUID, authorization: str) -> list[uuid.UUID]:
    """Every far end of the device's cables the caller's own connections read shows.

    The walk ends on an empty page, or once the distinct cables read reach `total` (issue
    #2021). A page shorter than `CONNECTIONS_PAGE_SIZE` does not end it: the next page is
    asked for from the row after the last one read. Cabling lists newest first
    (`created_at` descending, then `id`), so a cable created during the walk makes an
    honest later page repeat one: a repeated cable is not counted again and the walk goes
    on, which costs one more request when the last page then falls short of `total`. A
    listing not ended within `LIST_WALK_MAX_PAGES` pages, as from a cabling that
    answers its first page again for every `skip`, is an answer that cannot be used.
    """
    far: dict[uuid.UUID, None] = {}
    seen: set[uuid.UUID] = set()
    skip = 0
    for _page in list_walk_pages():
        try:
            resp = await call_service(
                settings.cabling_service_url,
                "GET",
                "/connections",
                params={
                    "device_id": str(device_id),
                    "skip": skip,
                    "limit": CONNECTIONS_PAGE_SIZE,
                },
                timeout=PEER_NAMES_DEADLINE_SECONDS,
                auth=ForwardedAuth(authorization=authorization),
            )
        except httpx.HTTPError as exc:
            raise unreachable("cabling", exc) from exc
        if resp.status_code != 200:
            raise answered(CONNECTIONS_CALL, resp.status_code)
        page, cables, total = _page_far_ends(resp, device_id)
        far.update(dict.fromkeys(page))
        seen.update(cables)
        skip += len(cables)
        if not cables or len(seen) >= total:
            return list(far)
    raise _unusable(CONNECTIONS_CALL)


def _switch_names_from_body(resp: httpx.Response) -> dict[uuid.UUID, str]:
    """Each returned switch's name by id. The body must be a list of objects, each
    with a UUID `id` and a string `name`. An entry is kept only when its
    `connection_type` is a switch's; one that is null, missing, or not a string is left
    out, never named."""
    try:
        items = read_json_body(resp, expect=list)
    except UpstreamBodyUnusable:
        raise _unusable(NAMES_CALL) from None
    names: dict[uuid.UUID, str] = {}
    for item in items:
        if not isinstance(item, dict):
            raise _unusable(NAMES_CALL)
        device_id = _uuid(item.get("id"))
        name = item.get("name")
        if device_id is None or not isinstance(name, str):
            raise _unusable(NAMES_CALL)
        if connection_type_is_switch(item.get("connection_type")):
            names[device_id] = name
    return names


async def _switch_names(device_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    names: dict[uuid.UUID, str] = {}
    for start in range(0, len(device_ids), INVENTORY_BATCH_MAX_IDS):
        batch = device_ids[start : start + INVENTORY_BATCH_MAX_IDS]
        try:
            resp = await call_service(
                settings.inventory_service_url,
                "POST",
                "/internal/devices/batch",
                json_body={"device_ids": [str(d) for d in batch]},
                timeout=PEER_NAMES_DEADLINE_SECONDS,
                auth=InternalTokenAuth(
                    token=settings.internal_api_token, missing_token_message=_MISSING_TOKEN
                ),
            )
        except httpx.HTTPError as exc:
            raise unreachable("inventory", exc) from exc
        if resp.status_code != 200:
            raise answered(NAMES_CALL, resp.status_code)
        names.update(_switch_names_from_body(resp))
    return names


async def fetch_cable_peer_names(
    device_id: uuid.UUID, authorization: str
) -> list[tuple[uuid.UUID, str]]:
    """The far ends of `device_id`'s cables the caller sees that are switches, each with
    its name, sorted by id. Raises `UpstreamUnavailable` for any failure (see the module
    docstring).

    `authorization` is the caller's own `Authorization` value (`Bearer <token>`).
    """
    if not settings.internal_api_token:
        # Checked before the first read, so a stack with no token sends nothing.
        raise UpstreamUnavailable(_MISSING_TOKEN)
    try:
        async with asyncio.timeout(PEER_NAMES_DEADLINE_SECONDS):
            far = await _far_ends(device_id, authorization)
            names = await _switch_names(far) if far else {}
    except TimeoutError:
        raise UpstreamUnavailable(PEER_NAMES_DEADLINE_PASSED) from None
    asked = set(far)
    return sorted(
        ((peer, name) for peer, name in names.items() if peer in asked), key=lambda p: str(p[0])
    )
