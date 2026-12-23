"""A stand-in cabling and inventory for find_path's hop names (issue #2149, AI-TOOL-16).

The world: a reservation of two DUTs, DUT_A and DUT_B, cabled to each other through two
switches, so cabling answers two shortest paths, A to SWITCH_GRANTED to B and A to
SWITCH_HIDDEN to B. Three callers, told apart by their bearer token: an admin sees
every device; a regular user whose device group grants the DUTs and SWITCH_GRANTED; and
a regular user granted the DUTs only. The stand-in for cabling redacts a hop through a
device its caller may not see (TOPO-PATH-9), and the stand-in for inventory's
`POST /devices/batch` answers only the requested devices that caller may see
(INV-BATCH-3), both keyed on the token the request carries, as the real services key
on the caller's JWT. `PathWorld` is the httpx.MockTransport handler; every request is
kept. Shared by `test_tools_path_names.py` and the stack twin in
`test_ai_mock_round_trip.py`.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
from app.config import settings
from app.services.tools import HIDDEN_HOP_DESCRIPTION, HTTP_TIMEOUT_SECONDS, ToolDispatcher

RESERVATION_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
DUT_A = "33333333-3333-3333-3333-333333333333"
DUT_B = "44444444-4444-4444-4444-444444444444"
SWITCH_GRANTED = "55555555-5555-5555-5555-555555555555"
SWITCH_HIDDEN = "66666666-6666-6666-6666-666666666666"
NAMES = {
    DUT_A: "dut-a",
    DUT_B: "dut-b",
    SWITCH_GRANTED: "granted-sw",
    SWITCH_HIDDEN: "hidden-sw",
}
PATHS = [[DUT_A, SWITCH_GRANTED, DUT_B], [DUT_A, SWITCH_HIDDEN, DUT_B]]

ADMIN = "admin-token"
GRANTED_USER = "granted-user-token"
PLAIN_USER = "plain-user-token"
VISIBLE = {
    ADMIN: set(NAMES),
    GRANTED_USER: {DUT_A, DUT_B, SWITCH_GRANTED},
    PLAIN_USER: {DUT_A, DUT_B},
}

RESERVATION_URL = f"{settings.reservations_service_url.rstrip('/')}/{RESERVATION_ID}"
PATHFIND_URL = f"{settings.cabling_service_url.rstrip('/')}/pathfind"
BATCH_URL = f"{settings.inventory_service_url.rstrip('/')}/devices/batch"

# Per caller: the words each hop of each path is called by, and the hop ids the
# caller's one batch read asks about, in path order.
CALLERS = {
    "admin": (
        ADMIN,
        [["dut-a", "granted-sw", "dut-b"], ["dut-a", "hidden-sw", "dut-b"]],
        [DUT_A, SWITCH_GRANTED, DUT_B, SWITCH_HIDDEN],
    ),
    "user-granted-the-switch": (
        GRANTED_USER,
        [["dut-a", "granted-sw", "dut-b"], ["dut-a", HIDDEN_HOP_DESCRIPTION, "dut-b"]],
        [DUT_A, SWITCH_GRANTED, DUT_B],
    ),
    "user-not-granted-a-switch": (
        PLAIN_USER,
        [
            ["dut-a", HIDDEN_HOP_DESCRIPTION, "dut-b"],
            ["dut-a", HIDDEN_HOP_DESCRIPTION, "dut-b"],
        ],
        [DUT_A, DUT_B],
    ),
}


def caller_of(request: httpx.Request) -> str:
    return request.headers["Authorization"].removeprefix("Bearer ")


def pathfind_answer(token: str, paths: list[list[str]] = PATHS) -> dict[str, Any]:
    """Cabling's answer for this caller: a hop outside their visibility redacted in
    place (TOPO-PATH-9)."""
    visible = VISIBLE[token]
    return {
        "reachable": True,
        "hop_count": len(paths[0]),
        "paths": [
            [
                (
                    {"device_id": hop, "port_in": "p1", "port_out": "p2", "hidden": False}
                    if hop in visible
                    else {"device_id": None, "port_in": None, "port_out": None, "hidden": True}
                )
                for hop in path
            ]
            for path in paths
        ],
    }


class PathWorld:
    """MockTransport handler for the reservation read, pathfind, and the batch read.
    `batch` replaces the batch answer for the failure cases, `pathfind_body` the
    pathfind answer; every request is kept."""

    def __init__(self, *, batch=None, paths=PATHS, pathfind_body=None) -> None:
        self.requests: list[httpx.Request] = []
        self._batch = batch
        self._paths = paths
        self._pathfind_body = pathfind_body

    def batch_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if str(r.url) == BATCH_URL]

    def pathfind_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if str(r.url) == PATHFIND_URL]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        token = caller_of(request)
        url = str(request.url)
        if request.method == "GET" and url == RESERVATION_URL:
            return httpx.Response(
                200, json={"id": str(RESERVATION_ID), "device_ids": [DUT_A, DUT_B]}
            )
        if request.method == "POST" and url == PATHFIND_URL:
            if self._pathfind_body is not None:
                return httpx.Response(200, json=self._pathfind_body)
            return httpx.Response(200, json=pathfind_answer(token, self._paths))
        if request.method == "POST" and url == BATCH_URL:
            if self._batch is not None:
                return self._batch(request)
            asked = json.loads(request.content)["device_ids"]
            items = [
                {"id": i, "name": NAMES[i], "template_name": "t"}
                for i in asked
                if i in VISIBLE[token] and i in NAMES
            ]
            return httpx.Response(200, json={"items": items})
        return httpx.Response(599, json={"detail": f"unexpected {request.method} {url}"})


def world_client(world: PathWorld) -> httpx.AsyncClient:
    """A client over the world with the dispatcher's own default timeout
    (HTTP_TIMEOUT_SECONDS), so a request that sets no timeout of its own shows it."""
    return httpx.AsyncClient(transport=httpx.MockTransport(world), timeout=HTTP_TIMEOUT_SECONDS)


async def find_path(world: PathWorld, token: str, **dispatcher_kwargs: Any) -> dict[str, Any]:
    """One find_path call through the real ToolDispatcher over the world."""
    client = world_client(world)
    async with ToolDispatcher(
        token=token, reservation_id=RESERVATION_ID, http_client=client, **dispatcher_kwargs
    ) as dispatcher:
        result = await dispatcher.dispatch(
            "find_path", {"source_device_id": DUT_A, "target_device_id": DUT_B}
        )
    await client.aclose()
    return result
