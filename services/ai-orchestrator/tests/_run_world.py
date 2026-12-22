"""A stand-in execution and inventory for the run list's names (issue #2178, AI-TOOL-17).

The world: one reservation whose runs hold every kind of id a run row can carry (a run
the asker started, one an administrator retried, one another user scheduled, a wiring
run on a transit switch, a health poll, a dynamic-instance run filed under a hypervisor,
a run with a deleted driver). Three callers, told apart by their bearer token as the
real services tell them apart by the JWT: an admin, a regular user whose device group
grants the DUT and the switch, and a regular user granted the DUT only.

The stand-in for execution answers every run to every caller. The real one leaves out a
non-admin's runs on devices they may not see (CFG-RUN-3), so these answers are wider than
any it gives: what stays unnamed here is unnamed by the reads, not by that filter. The
stand-in for inventory names a device only to a caller who may see it (INV-BATCH-3), a
driver to any caller, and a hypervisor to the admin only. `RunWorld` is the
httpx.MockTransport handler; every request is kept.
"""

from __future__ import annotations

import inspect
import json
import uuid
from typing import Any

import httpx
from app.config import settings
from app.services.tools import (
    HEALTH_POLL_USER_DESCRIPTION,
    HTTP_TIMEOUT_SECONDS,
    HYPERVISOR_DESCRIPTION,
    OTHER_ADMIN_DESCRIPTION,
    OTHER_USER_DESCRIPTION,
    UNNAMED_DRIVER_DESCRIPTION,
    UNNAMED_HOP_DESCRIPTION,
    WIRING_USER_DESCRIPTION,
    ToolDispatcher,
)

RESERVATION_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
DUT = "33333333-3333-3333-3333-333333333333"
SWITCH = "55555555-5555-5555-5555-555555555555"
HYPERVISOR = "77777777-7777-7777-7777-777777777777"
DEVICE_NAMES = {DUT: "dut-a", SWITCH: "transit-sw"}
HYPERVISOR_NAME = "norad-hv"

MGMT_DRIVER = "aaaaaaaa-0000-0000-0000-000000000001"
L1_DRIVER = "aaaaaaaa-0000-0000-0000-000000000002"
HV_DRIVER = "aaaaaaaa-0000-0000-0000-000000000003"
GONE_DRIVER = "aaaaaaaa-0000-0000-0000-000000000004"
DRIVER_NAMES = {MGMT_DRIVER: "frr-mgmt", L1_DRIVER: "mock-l1", HV_DRIVER: "proxmox"}

NIL = "00000000-0000-0000-0000-000000000000"
OTHER_USER = "bbbbbbbb-0000-0000-0000-000000000001"
OTHER_ADMIN = "bbbbbbbb-0000-0000-0000-000000000002"

ADMIN = "admin-token"
GRANTED_USER = "granted-user-token"
PLAIN_USER = "plain-user-token"
# Per token: the caller's id and username, as the token's own claims give them.
IDENTITY = {
    ADMIN: (uuid.UUID("cccccccc-0000-0000-0000-000000000001"), "ada-admin"),
    GRANTED_USER: (uuid.UUID("cccccccc-0000-0000-0000-000000000002"), "gail"),
    PLAIN_USER: (uuid.UUID("cccccccc-0000-0000-0000-000000000003"), "pat"),
}
VISIBLE = {ADMIN: {DUT, SWITCH}, GRANTED_USER: {DUT, SWITCH}, PLAIN_USER: {DUT}}
CALLERS = {
    "admin": ADMIN,
    "user-granted-the-switch": GRANTED_USER,
    "user-not-granted-the-switch": PLAIN_USER,
}

_INVENTORY = settings.inventory_service_url.rstrip("/")
RUNS_URL = f"{settings.execution_service_url.rstrip('/')}/runs"
BATCH_URL = f"{_INVENTORY}/devices/batch"
DRIVERS_URL = f"{_INVENTORY}/drivers"
HYPERVISORS_URL = f"{_INVENTORY}/hypervisors"


def run(action: str, device: str, driver: str, user: str, initiator: str, retried_by=None):
    return {
        "id": str(uuid.uuid5(uuid.NAMESPACE_OID, action)),
        "device_id": device,
        "driver_id": driver,
        "driver_sha256": "0" * 64,
        "action": action,
        "status": "SUCCESS",
        "reservation_id": str(RESERVATION_ID),
        "user_id": user,
        "initiator": initiator,
        "retried_by": retried_by,
        "input_params": {"dry_run": False},
        "output": None,
        "error": None,
    }


def runs_of(token: str) -> list[dict[str, Any]]:
    """The reservation's runs, `token`'s caller being its owner."""
    me = str(IDENTITY[token][0])
    return [
        run("configure", DUT, MGMT_DRIVER, me, "user"),
        run("retried", DUT, MGMT_DRIVER, me, "retry", OTHER_ADMIN),
        run("scheduled", DUT, MGMT_DRIVER, OTHER_USER, "scheduled_apply"),
        run("connect", SWITCH, L1_DRIVER, NIL, "wiring"),
        run("status", DUT, GONE_DRIVER, NIL, "health_poll"),
        run("create_instance", HYPERVISOR, HV_DRIVER, me, "dynamic_instance"),
    ]


def words_for(token: str) -> list[tuple[str, str, str, str | None]]:
    """What each run of `runs_of(token)` is called by: device, driver, user, retrier."""
    me = IDENTITY[token][1]
    switch = DEVICE_NAMES[SWITCH] if SWITCH in VISIBLE[token] else UNNAMED_HOP_DESCRIPTION
    host = HYPERVISOR_NAME if token == ADMIN else HYPERVISOR_DESCRIPTION
    return [
        ("dut-a", "frr-mgmt", me, None),
        ("dut-a", "frr-mgmt", me, OTHER_ADMIN_DESCRIPTION),
        ("dut-a", "frr-mgmt", OTHER_USER_DESCRIPTION, None),
        (switch, "mock-l1", WIRING_USER_DESCRIPTION, None),
        ("dut-a", UNNAMED_DRIVER_DESCRIPTION, HEALTH_POLL_USER_DESCRIPTION, None),
        (host, "proxmox", me, None),
    ]


def caller_of(request: httpx.Request) -> str:
    return request.headers["Authorization"].removeprefix("Bearer ")


class RunWorld:
    """MockTransport handler for the run list and its name reads. `rows` replaces the
    runs; `batch`, `driver`, and `hypervisor` replace one read's answer (sync or async)."""

    def __init__(self, *, rows=None, batch=None, driver=None, hypervisor=None) -> None:
        self.requests: list[httpx.Request] = []
        self._rows = rows
        self._replaced = {"batch": batch, "driver": driver, "hypervisor": hypervisor}

    def to(self, url_prefix: str) -> list[httpx.Request]:
        return [r for r in self.requests if str(r.url).startswith(url_prefix)]

    def name_reads(self) -> list[httpx.Request]:
        return self.to(BATCH_URL) + self.to(DRIVERS_URL) + self.to(HYPERVISORS_URL)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        token, url = caller_of(request), str(request.url)
        if url.startswith(f"{RUNS_URL}?"):
            rows = runs_of(token) if self._rows is None else self._rows
            return httpx.Response(200, json={"items": rows, "total": len(rows)})
        for kind, prefix, answer in (
            ("batch", BATCH_URL, self._devices),
            ("driver", f"{DRIVERS_URL}/", self._driver),
            ("hypervisor", f"{HYPERVISORS_URL}/", self._hypervisor),
        ):
            if url.startswith(prefix):
                result = (self._replaced[kind] or answer)(request)
                return await result if inspect.isawaitable(result) else result
        return httpx.Response(599, json={"detail": f"unexpected {request.method} {url}"})

    @staticmethod
    def _devices(request: httpx.Request) -> httpx.Response:
        asked = json.loads(request.content)["device_ids"]
        seen = VISIBLE[caller_of(request)]
        return httpx.Response(
            200, json={"items": [{"id": i, "name": DEVICE_NAMES[i]} for i in asked if i in seen]}
        )

    @staticmethod
    def _driver(request: httpx.Request) -> httpx.Response:
        driver_id = request.url.path.rsplit("/", 1)[1]
        if driver_id not in DRIVER_NAMES:
            return httpx.Response(404, json={"detail": "Driver not found"})
        return httpx.Response(200, json={"id": driver_id, "name": DRIVER_NAMES[driver_id]})

    @staticmethod
    def _hypervisor(request: httpx.Request) -> httpx.Response:
        if caller_of(request) != ADMIN:
            return httpx.Response(403, json={"detail": "Admin or superadmin role required"})
        return httpx.Response(200, json={"id": HYPERVISOR, "name": HYPERVISOR_NAME})


def world_client(world: RunWorld) -> httpx.AsyncClient:
    """A client with the dispatcher's own default timeout, so a request that sets none of
    its own shows it."""
    return httpx.AsyncClient(transport=httpx.MockTransport(world), timeout=HTTP_TIMEOUT_SECONDS)


def dispatcher_for(client: httpx.AsyncClient, token: str, **kwargs: Any) -> ToolDispatcher:
    """The dispatcher as the assistant's routes build it for this caller."""
    caller_id, caller_name = IDENTITY[token]
    identity = {"caller_id": caller_id, "caller_name": caller_name}
    return ToolDispatcher(
        token=token, reservation_id=RESERVATION_ID, http_client=client, **{**identity, **kwargs}
    )


async def list_runs(world: RunWorld, token: str, **kwargs: Any) -> dict[str, Any]:
    """One run-list call through the real ToolDispatcher over the world."""
    kwargs.setdefault("char_cap", 10**6)
    async with world_client(world) as client:
        async with dispatcher_for(client, token, **kwargs) as dispatcher:
            return await dispatcher.dispatch("list_executions_for_reservation", {})
