"""The stack objects the topology editor journeys need (issue #1303).

A journey on a shared stack must not depend on what the stack already holds:
the CI integration job's stack has no palette devices once its integration
tests have cleaned up, and a seeded stack's devices may be reserved or wired.
`Lab` therefore creates, through the API, everything a journey reads: a no-op
Management driver (so the devices are DUTs and the equipment browser lists
them, TOPO-UI-3), a device template and a port template, two PHYSICAL devices
with three ports each, and optionally cables joining port i of one device to
port i of the other. `Cleanup` holds the topologies and reservations a test
creates on top of it.

Teardown follows the contract in docs/specs/TESTING.md, through the checked
helpers of `tests/integration`: every reservation is cancelled (a 204 is
required) before any topology is deleted (`delete_topology_checked`), every
cable is deleted before the devices, and the devices go through
`delete_devices_checked`, which also clears a cable left behind and waits out
a device still held by a just-cancelled reservation. Templates and the driver
are deleted last and must answer 204 or 404. Every refusal is collected and
raised as one AssertionError, so nothing is left on the stack silently. What
stays by design: a cancelled reservation keeps its row (the reservations list
shows it as CANCELLED), as for every e2e reservation.

The checked helpers are async (they serve the integration suite's
`httpx.AsyncClient`); `StackApi.run_checked` runs one on its own event loop
in a worker thread, because the Playwright sync API keeps an event loop
running in the test's own thread, where `asyncio.run` refuses to start.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from tests.integration._device_teardown import delete_devices_checked
from tests.integration._topology_teardown import delete_topology_checked

from .conftest import HOST_BASE_URL, driver_tarball

PORTS_PER_DEVICE = 3
ACTIVE_POLL_SECONDS = 30
TERMINAL = ("FAILED", "CANCELLED", "COMPLETED")


class StackApi:
    """The HERD API under one admin access token, sync for the journeys and
    async (in a worker thread) for the checked teardown helpers."""

    def __init__(self, token: str, base_url: str = HOST_BASE_URL, transport=None) -> None:
        self.base_url = f"{base_url}/api"
        self.headers = {"Authorization": f"Bearer {token}"}
        self.transport = transport

    def call(self, method: str, path: str, **kwargs) -> httpx.Response:
        """Send one request; any status outside 2xx fails with the body."""
        with httpx.Client(
            base_url=self.base_url,
            headers=self.headers,
            verify=False,
            timeout=30.0,
            transport=self.transport,
        ) as client:
            resp = client.request(method, path, **kwargs)
        if resp.status_code // 100 != 2:
            raise AssertionError(
                f"{method} {path} answered {resp.status_code}, expected 2xx: {resp.text}"
            )
        return resp

    def delete(self, path: str) -> str | None:
        """DELETE `path`; None when it is gone (204 or 404), else the refusal."""
        try:
            with httpx.Client(
                base_url=self.base_url,
                headers=self.headers,
                verify=False,
                timeout=30.0,
                transport=self.transport,
            ) as client:
                resp = client.delete(path)
        except httpx.HTTPError as exc:
            return f"DELETE {path} failed: {type(exc).__name__}: {exc}"
        if resp.status_code in (204, 404):
            return None
        return f"DELETE {path} answered {resp.status_code}: {resp.text}"

    def run_checked(self, helper, *args):
        """Run an async checked helper `helper(client, *args)` to completion and
        return its result, raising what it raised."""

        async def main():
            async with httpx.AsyncClient(
                base_url=self.base_url,
                headers=self.headers,
                verify=False,
                timeout=30.0,
                transport=self.transport,
            ) as client:
                return await helper(client, *args)

        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, main()).result()


@dataclass
class LabDevice:
    record: dict
    # Sorted by name: index i is the port the lab's cable i joins.
    ports: list[dict]

    @property
    def id(self) -> str:
        return self.record["id"]

    @property
    def name(self) -> str:
        return self.record["name"]


@dataclass
class Lab:
    """A driver, two templates, devices `a` and `b`, and their cables."""

    api: StackApi
    label: str
    suffix: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    driver_id: str | None = None
    template_ids: list[str] = field(default_factory=list)
    devices: list[LabDevice] = field(default_factory=list)
    cable_ids: list[str] = field(default_factory=list)

    @property
    def a(self) -> LabDevice:
        return self.devices[0]

    @property
    def b(self) -> LabDevice:
        return self.devices[1]

    def name(self, kind: str) -> str:
        return f"e2e-smoke-{self.label}-{kind}-{self.suffix}"

    def build(self, *, cables: int) -> Lab:
        """Create everything; each id is recorded as soon as it exists, so a
        failure part way leaves `teardown` a complete list."""
        files = {"file": ("e2e-smoke-driver.tar.gz", driver_tarball(), "application/gzip")}
        self.driver_id = self.api.call(
            "POST",
            "/inventory/drivers",
            files=files,
            data={
                "name": self.name("drv"),
                "connection_type": "Management",
                "description": "topology editor smoke journeys",
            },
        ).json()["id"]
        device_template = self.api.call(
            "POST",
            "/inventory/templates",
            json={
                "name": self.name("devtmpl"),
                "template_type": "device",
                "driver_id": self.driver_id,
                "vendor": "e2e-smoke",
                "model": "fixture",
                "sections": [{"name": "General", "fields": []}],
            },
        ).json()["id"]
        self.template_ids.append(device_template)
        port_template = self.api.call(
            "POST",
            "/inventory/templates",
            json={
                "name": self.name("porttmpl"),
                "template_type": "port",
                "sections": [{"name": "General", "fields": []}],
            },
        ).json()["id"]
        self.template_ids.append(port_template)
        for side in ("a", "b"):
            record = self.api.call(
                "POST",
                "/inventory/devices",
                json={
                    "name": self.name(side),
                    "template_id": device_template,
                    "topology_type": "PHYSICAL",
                },
            ).json()
            device = LabDevice(record, [])
            self.devices.append(device)
            ports = self.api.call(
                "POST",
                f"/inventory/devices/{record['id']}/ports/bulk",
                json={
                    "name_prefix": f"sm{side}-",
                    "starting_index": 1,
                    "instances": PORTS_PER_DEVICE,
                    "template_id": port_template,
                },
            ).json()
            device.ports = sorted(ports, key=lambda p: p["name"])
            assert len(device.ports) == PORTS_PER_DEVICE, device.ports
        for i in range(cables):
            self.cable_ids.append(
                self.api.call(
                    "POST",
                    "/cabling/connections",
                    json={
                        "device_a_id": self.a.id,
                        "port_a": self.a.ports[i]["name"],
                        "device_b_id": self.b.id,
                        "port_b": self.b.ports[i]["name"],
                        "notes": self.name(f"cable{i + 1}"),
                    },
                ).json()["id"]
            )
        return self

    def wait_active(self, reservation_id: str) -> str:
        """Poll the reservation until it is ACTIVE or terminal; its last status."""
        deadline = time.monotonic() + ACTIVE_POLL_SECONDS
        status = "unknown"
        while time.monotonic() < deadline:
            status = self.api.call("GET", f"/reservations/{reservation_id}").json()["status"]
            if status == "ACTIVE" or status in TERMINAL:
                return status
            time.sleep(1)
        return status

    def teardown(self) -> None:
        """Cables, then devices (checked), then templates and the driver."""
        failures: list[str] = []
        for cable_id in self.cable_ids:
            refusal = self.api.delete(f"/cabling/connections/{cable_id}")
            if refusal:
                failures.append(refusal)
        if self.devices:
            try:
                self.api.run_checked(delete_devices_checked, [d.id for d in self.devices])
            except Exception as exc:
                failures.append(f"{type(exc).__name__}: {exc}")
        for template_id in self.template_ids:
            refusal = self.api.delete(f"/inventory/templates/{template_id}")
            if refusal:
                failures.append(refusal)
        if self.driver_id:
            refusal = self.api.delete(f"/inventory/drivers/{self.driver_id}")
            if refusal:
                failures.append(refusal)
        if failures:
            raise AssertionError("lab teardown left objects behind: " + "; ".join(failures))


class Cleanup:
    """Topologies and reservations one test (or one module) created."""

    def __init__(self, api: StackApi) -> None:
        self.api = api
        self.topology_ids: list[str] = []
        self.reservation_ids: list[str] = []

    def topology(self, name: str, canvas: dict | None = None) -> str:
        topology_id = self.api.call("POST", "/cabling/topologies", json={"name": name}).json()["id"]
        self.topology_ids.append(topology_id)
        if canvas is not None:
            self.api.call("PUT", f"/cabling/topologies/{topology_id}", json={"canvas_data": canvas})
        return topology_id

    def reservation(self, device_ids: list[str], topology_id: str | None, purpose: str) -> str:
        now = datetime.now(timezone.utc)
        reservation_id = self.api.call(
            "POST",
            "/reservations/",
            json={
                "device_ids": device_ids,
                "topology_id": topology_id,
                "purpose": purpose,
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(minutes=30)).isoformat(),
            },
        ).json()["id"]
        self.reservation_ids.append(reservation_id)
        return reservation_id

    def close(self) -> None:
        """Cancel every reservation, then delete every topology (checked)."""
        failures: list[str] = []
        for reservation_id in self.reservation_ids:
            refusal = self.api.delete(f"/reservations/{reservation_id}")
            if refusal:
                failures.append(refusal)
        for topology_id in self.topology_ids:
            try:
                self.api.run_checked(delete_topology_checked, topology_id)
            except Exception as exc:
                failures.append(f"{type(exc).__name__}: {exc}")
        if failures:
            raise AssertionError("cleanup left objects behind: " + "; ".join(failures))


def device_node(node_id: str, device: LabDevice, x: int, y: int) -> dict:
    """A thin stored device node; the editor hydrates the rest (TOPO-UI-1)."""
    return {
        "id": node_id,
        "type": "deviceNode",
        "position": {"x": x, "y": y},
        "data": {"device": {"id": device.id}},
    }


def line(
    edge_id: str,
    source: tuple[str, dict, str],
    target: tuple[str, dict, str],
    layer: str,
) -> dict:
    """A stored line; `source` and `target` are (node id, port, handle id)."""
    return {
        "id": edge_id,
        "source": source[0],
        "target": target[0],
        "sourceHandle": source[2],
        "targetHandle": target[2],
        "type": "layerEdge",
        "data": {
            "layer": layer,
            "source_port_id": source[1]["id"],
            "source_port_name": source[1]["name"],
            "target_port_id": target[1]["id"],
            "target_port_name": target[1]["name"],
        },
    }
