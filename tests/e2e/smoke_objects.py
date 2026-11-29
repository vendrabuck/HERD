"""The objects the smoke pass's parameter routes open (issue #1303).

`/inventory/:id`, `/templates/:id`, `/topology/:id`, `/admin/groups/:id`, and
`/admin/device-groups/:id` need an object to show. `SmokeObjects.ensure`
creates one of each through the API, once per smoke module, the first time a
parameter route asks: a Management driver from the package the caller passes
(the smoke module passes the conftest's `driver_tarball()`), a device
template on it, a device of that template (no ports), an empty topology, a
user group, and a device group, all named `smoke-1303-<kind>-<suffix>` with a
suffix drawn when the holder is built. `values` then holds exactly the keys of
`smoke_routes.PLACEHOLDERS`. When a create fails, the test that asked fails
with the answer, and every later ask skips with a reason naming that test, so
the report shows one failure, not one per page (the sign-in's rule).

`teardown` deletes what was created, in the teardown contract's order
(docs/specs/TESTING.md): the topology through `delete_topology_checked` (no
reservation names it), the device through `delete_device_checked` (cables
cleared, an in-use refusal waited out, else raised), then the template, the
driver, and the two groups, each answered 204 or 404 or raised. Every delete
is attempted before one `SmokeTeardownError` names every refusal, so a stuck
object never hides another.

The calls run in an `httpx.AsyncClient` (the integration helpers are async),
on a worker thread through `asyncio.run`: sync Playwright keeps an event loop
running on the test's own thread, where `asyncio.run` raises.
"""

from __future__ import annotations

import asyncio
import secrets
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from ..integration._device_teardown import IN_USE_WAIT_SECONDS, delete_device_checked
from ..integration._topology_teardown import delete_topology_checked
from .smoke_routes import PLACEHOLDERS

NAME_PREFIX = "smoke-1303"


class SmokeObjectError(AssertionError):
    """A create the parameter routes need was refused."""


class SmokeTeardownError(AssertionError):
    """A delete of a smoke object was refused and the object is left behind."""


def run_in_worker(factory):
    """Run the coroutine `factory()` builds to completion on a worker thread's own
    event loop and return its result (or raise its exception)."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(factory())).result()


async def _created(client: httpx.AsyncClient, path: str, **kwargs) -> dict:
    resp = await client.post(path, **kwargs)
    if resp.status_code != 201:
        raise SmokeObjectError(f"POST {path} answered {resp.status_code}: {resp.text}")
    return resp.json()


async def delete_checked(client: httpx.AsyncClient, path: str) -> None:
    """DELETE `path`; raise SmokeTeardownError unless it answered 204 or 404."""
    resp = await client.delete(path)
    if resp.status_code not in (204, 404):
        raise SmokeTeardownError(f"DELETE {path} answered {resp.status_code}: {resp.text}")


class SmokeObjects:
    """The smoke module's created objects: built once, torn down once.

    `api_base` is the gateway's `/api` URL and `driver_package` the driver
    tarball to upload. The tests/e2e conftest is not imported here, so a
    stack-free unit test can load this module.
    """

    def __init__(
        self,
        api_base: str,
        driver_package: bytes,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        in_use_wait_seconds: float = IN_USE_WAIT_SECONDS,
    ) -> None:
        self.api_base = api_base
        self.driver_package = driver_package
        self.suffix = secrets.token_hex(4)
        self.ids: dict[str, str] = {}
        self.values: dict[str, str] = {}
        self.failed_in: str | None = None
        self._token: str | None = None
        self._transport = transport
        self._in_use_wait_seconds = in_use_wait_seconds

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.api_base,
            headers={"Authorization": f"Bearer {self._token}"},
            verify=False,
            timeout=30.0,
            transport=self._transport,
        )

    def _name(self, kind: str) -> str:
        return f"{NAME_PREFIX}-{kind}-{self.suffix}"

    def ensure(self, token: str, nodeid: str) -> dict[str, str]:
        """The placeholder values, creating the objects on the first call."""
        if self.values:
            return self.values
        if self.failed_in is not None:
            pytest.skip(
                f"not run: creating the smoke objects failed in {self.failed_in}, "
                "which reports the failure once for the whole smoke pass"
            )
        self._token = token
        try:
            run_in_worker(self._create)
        except Exception:
            self.failed_in = nodeid
            raise
        return self.values

    async def _create(self) -> None:
        async with self._client() as client:
            driver = await _created(
                client,
                "/inventory/drivers",
                files={"file": ("smoke-driver.tar.gz", self.driver_package, "application/gzip")},
                data={
                    "name": self._name("driver"),
                    "connection_type": "Management",
                    "description": "smoke pass driver (issue #1303)",
                },
            )
            self.ids["driver"] = driver["id"]
            template = await _created(
                client,
                "/inventory/templates",
                json={
                    "name": self._name("template"),
                    "template_type": "device",
                    "driver_id": driver["id"],
                    "vendor": "smoke",
                    "model": "fixture",
                    "sections": [{"name": "General", "fields": []}],
                },
            )
            self.ids["template"] = template["id"]
            device = await _created(
                client,
                "/inventory/devices",
                json={
                    "name": self._name("device"),
                    "template_id": template["id"],
                    "topology_type": "PHYSICAL",
                },
            )
            self.ids["device"] = device["id"]
            topology = await _created(
                client, "/cabling/topologies", json={"name": self._name("topology")}
            )
            self.ids["topology"] = topology["id"]
            group = await _created(client, "/auth/groups", json={"name": self._name("group")})
            self.ids["group"] = group["id"]
            device_group = await _created(
                client, "/inventory/device-groups", json={"name": self._name("device-group")}
            )
            self.ids["device_group"] = device_group["id"]
        values = {}
        for kind, body in (
            ("device", device),
            ("template", template),
            ("topology", topology),
            ("group", group),
            ("device_group", device_group),
        ):
            values[f"{kind}_id"] = body["id"]
            values[f"{kind}_name"] = body["name"]
        assert set(values) == PLACEHOLDERS, sorted(set(values) ^ PLACEHOLDERS)
        self.values = values

    def teardown(self) -> None:
        """Delete every created object; raise one SmokeTeardownError naming every refusal."""
        if self.ids:
            run_in_worker(self._teardown)

    async def _teardown(self) -> None:
        ids = self.ids
        steps = []
        if "topology" in ids:
            steps.append(("topology", lambda c: delete_topology_checked(c, ids["topology"])))
        if "device" in ids:
            steps.append(
                (
                    "device",
                    lambda c: delete_device_checked(
                        c, ids["device"], in_use_wait_seconds=self._in_use_wait_seconds
                    ),
                )
            )
        for kind, path in (
            ("template", "/inventory/templates/{}"),
            ("driver", "/inventory/drivers/{}"),
            ("device_group", "/inventory/device-groups/{}"),
            ("group", "/auth/groups/{}"),
        ):
            if kind in ids:
                steps.append((kind, lambda c, p=path.format(ids[kind]): delete_checked(c, p)))
        failures: list[str] = []
        async with self._client() as client:
            for kind, step in steps:
                try:
                    await step(client)
                except Exception as exc:
                    failures.append(f"{kind} {ids[kind]}: {exc}")
        if failures:
            raise SmokeTeardownError("smoke objects left behind: " + "; ".join(failures))
