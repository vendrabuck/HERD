"""What the assistant hands the model for a wiring run on a transit switch, and for the
reservation's topology (issue #2178).

Against a running stack on the scripted AI mock: two DUTs cabled through one mock L1
switch are booked with a topology that joins them, so activation drives the switch and
execution records its runs under the reservation, on a device that is not one of the
reservation's own, under the nil user id. The owner asks the assistant with the mock's
`runs` directive: the mock calls list_executions_for_reservation, the product dispatches
it to the real execution and inventory with the asker's own token, and the mock answers
with every run's device, driver, and person written exactly as the tool result gave them,
an id when that is all it got. So the answer is what the service sent to the model
(AI-TOOL-17). The `seed` directive answers with a line of the seed the same way
(AI-CONV-2). Three askers, one reservation each or a changed grant:

- an admin owner: each run names the switch and the driver, and HERD's wiring system as
  who ran it;
- a regular owner granted the DUTs and the switch: the same;
- the same regular owner once the switch is out of their device group: no run at all,
  since execution lists a non-admin only runs on devices they may see (CFG-RUN-3).

No answer holds an id or, for the last asker, the switch's name. A real model's own
wording is not judged here (`make test-integration-ai` is the opt-in for that).

Self-seeding: the driver, template, and switch, the two DUTs (through `fresh_devices`),
the cables, then the grant (cabling refuses a cable between devices of different device
groups, so the grant comes after the cables). Teardown follows the contract: each
reservation is cancelled, and its wiring seen released, before its topology is deleted
through `delete_topology_checked`, and every device goes through `delete_device_checked`,
which removes its cables first.
"""

import asyncio
import io
import re
import tarfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from _ai_helpers import ai_mock_settings, require_ai_mock

from ._device_teardown import delete_device_checked
from ._topology_teardown import delete_topology_checked

pytestmark = pytest.mark.asyncio

_MOCK_L1_DIR = Path(__file__).resolve().parents[2] / "drivers" / "mock_l1"
_UUID = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")
_PREFIX = "herd-ai-mock answer: "
# One run's row is about 1,250 characters with its names, and the tool result is cut at the
# stack's ASSISTANT_TOOL_RESULT_CHAR_CAP (8000), so a few runs are asked for.
_RUNS_ASKED = 3


async def _delete_each(admin_client, *paths: str | None) -> None:
    """Delete each path that is not None, in order, then fail if any was refused."""
    refused = []
    for path in paths:
        if path is not None:
            resp = await admin_client.delete(path)
            if resp.status_code != 204:
                refused.append(f"{path}: {resp.status_code} {resp.text}")
    assert not refused, refused


@pytest.fixture
async def l1_switch(admin_client):
    """A mock L1 switch with its own driver and template, deleted afterwards."""
    suffix = uuid.uuid4().hex[:8]
    driver = template = switch = None
    try:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name in ("driver.py", "driver_metadata.json"):
                tf.add(_MOCK_L1_DIR / name, arcname=name)
        resp = await admin_client.post(
            "/inventory/drivers",
            files={"file": ("mock_l1.tar.gz", buf.getvalue(), "application/gzip")},
            data={"name": f"int-2178-l1-{suffix}", "connection_type": "Layer 1 Switch"},
        )
        resp.raise_for_status()
        driver = resp.json()
        resp = await admin_client.post(
            "/inventory/templates",
            json={
                "name": f"int-2178-l1-tmpl-{suffix}",
                "template_type": "device",
                "driver_id": driver["id"],
                "vendor": "IntegrationVendor",
                "model": "MockL1Switch",
                "sections": [
                    {
                        "name": "General",
                        "fields": [{"key": "model", "label": "Model", "type": "string"}],
                    }
                ],
            },
        )
        resp.raise_for_status()
        template = resp.json()
        resp = await admin_client.post(
            "/inventory/devices",
            json={
                "name": f"int-2178-transit-sw-{suffix}",
                "template_id": template["id"],
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "field_data": {"model": "test"},
            },
        )
        resp.raise_for_status()
        switch = resp.json()
        yield switch, driver
    finally:
        if switch:
            await delete_device_checked(admin_client, switch["id"])
        await _delete_each(
            admin_client,
            f"/inventory/templates/{template['id']}" if template else None,
            f"/inventory/drivers/{driver['id']}" if driver else None,
        )


@pytest.fixture
async def user_device_group(admin_client, user_client):
    """The id of an empty device group shown to the session's regular user; it and its
    user group are deleted afterwards."""
    suffix = uuid.uuid4().hex[:8]
    me = await user_client.get("/auth/me")
    me.raise_for_status()
    assert me.json()["role"] == "user"
    user_group = device_group = None
    try:
        resp = await admin_client.post(
            "/auth/groups", json={"name": f"int-2178-ug-{suffix}", "description": "runs"}
        )
        resp.raise_for_status()
        user_group = resp.json()["id"]
        resp = await admin_client.post(
            f"/auth/groups/{user_group}/members/bulk", json={"user_ids": [me.json()["id"]]}
        )
        resp.raise_for_status()
        resp = await admin_client.post(
            "/inventory/device-groups",
            json={"name": f"int-2178-dg-{suffix}", "description": "runs"},
        )
        resp.raise_for_status()
        device_group = resp.json()["id"]
        resp = await admin_client.post(
            f"/inventory/device-groups/{device_group}/permissions/bulk",
            json={"user_group_ids": [user_group]},
        )
        resp.raise_for_status()
        yield device_group
    finally:
        await _delete_each(
            admin_client,
            f"/inventory/device-groups/{device_group}" if device_group else None,
            f"/auth/groups/{user_group}" if user_group else None,
        )


async def _cable(admin_client, dut_id: str, switch_id: str, switch_port: str) -> None:
    resp = await admin_client.post(
        "/cabling/connections",
        json={
            "device_a_id": dut_id,
            "port_a": "eth0",
            "device_b_id": switch_id,
            "port_b": switch_port,
            "connection_type": "L1",
        },
    )
    assert resp.status_code in (200, 201), resp.text


class _Booking:
    """One owner's topology and ACTIVE reservation over the two DUTs."""

    def __init__(self, client, admin_client) -> None:
        self._client = client
        self._admin = admin_client
        self.topology_name = f"int-2178-topo-{uuid.uuid4().hex[:8]}"
        self.topology_id: str | None = None
        self.reservation_id: str | None = None

    async def start(self, a_id: str, b_id: str) -> None:
        resp = await self._client.post("/cabling/topologies", json={"name": self.topology_name})
        resp.raise_for_status()
        self.topology_id = resp.json()["id"]
        edge = {"id": "e1", "source": "nA", "target": "nB"}
        canvas = {
            "nodes": [
                {"id": "nA", "data": {"device": {"id": a_id}}},
                {"id": "nB", "data": {"device": {"id": b_id}}},
            ],
            "edges": [{**edge, "data": {"layer": "L1", "isProposal": False}}],
        }
        resp = await self._client.put(
            f"/cabling/topologies/{self.topology_id}", json={"canvas_data": canvas}
        )
        resp.raise_for_status()
        now = datetime.now(timezone.utc)
        resp = await self._client.post(
            "/reservations/",
            json={
                "device_ids": [a_id, b_id],
                "topology_id": self.topology_id,
                "purpose": "assistant run names integration",
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
            },
        )
        assert resp.status_code == 201, resp.text
        self.reservation_id = resp.json()["id"]
        await self._until_every_connection("ACTIVE")

    async def _until_every_connection(self, status: str) -> None:
        deadline = asyncio.get_running_loop().time() + 30
        seen: object = None
        while asyncio.get_running_loop().time() < deadline:
            resp = await self._admin.get(f"/reservations/{self.reservation_id}/wiring-status")
            assert resp.status_code == 200, resp.text
            seen = [c["status"] for c in resp.json()["connections"]]
            if seen and set(seen) == {status}:
                return
            await asyncio.sleep(0.5)
        raise AssertionError(f"the wiring never became {status}: {seen}")

    async def stop(self) -> None:
        """Cancel, wait for the switch to be released, then delete the topology; a
        refusal anywhere fails the test."""
        if self.reservation_id:
            resp = await self._client.delete(f"/reservations/{self.reservation_id}")
            assert resp.status_code == 204, resp.text
            resp = await self._admin.get(f"/reservations/{self.reservation_id}/wiring-status")
            assert resp.status_code == 200, resp.text
            if resp.json()["connections"]:
                await self._until_every_connection("RELEASED")
        if self.topology_id:
            await delete_topology_checked(self._admin, self.topology_id)


async def _ask(base_url, token, reservation_id, directive, tools) -> str:
    """The mock's answer to one directive in a new conversation, without its prefix."""
    async with httpx.AsyncClient(verify=False, timeout=60.0) as client:
        resp = await client.post(
            f"{base_url}/ai/reservations/{reservation_id}/assistant",
            json={"question": f"herd-ai-mock:{directive}"},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200, f"expected 200, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert body["model"] == ai_mock_settings()["AI_MODEL"]
    assert [(c["name"], c["error"]) for c in body["tool_calls"]] == [(t, None) for t in tools]
    assert body["answer"].startswith(_PREFIX), body["answer"]
    assert _UUID.search(body["answer"]) is None, body["answer"]
    return body["answer"].removeprefix(_PREFIX)


async def _ask_runs(base_url, token, reservation_id) -> str:
    tools = ["list_executions_for_reservation"]
    return await _ask(base_url, token, reservation_id, f"runs {_RUNS_ASKED}", tools)


def _assert_wiring_runs_named(answer: str, switch: dict, driver: dict) -> None:
    head, *runs = answer.split("; ")
    assert runs and head == f"the reservation has {len(runs)} runs", answer
    named = f" on {switch['name']} with {driver['name']} by HERD's wiring system"
    for line in runs:
        assert re.fullmatch(rf"run \d+: \w+{re.escape(named)}", line), answer


@pytest.mark.timeout(240)
async def test_the_assistant_names_a_wiring_runs_switch_driver_and_the_topology(
    base_url,
    admin_client,
    admin_token,
    user_client,
    user_token,
    fresh_devices,
    l1_switch,
    user_device_group,
):
    require_ai_mock()
    switch, driver = l1_switch
    dut_a, dut_b = await fresh_devices(2)
    await _cable(admin_client, dut_a["id"], switch["id"], "p1")
    await _cable(admin_client, dut_b["id"], switch["id"], "p2")
    resp = await admin_client.post(
        f"/inventory/device-groups/{user_device_group}/devices/bulk",
        json={"device_ids": [dut_a["id"], dut_b["id"], switch["id"]]},
    )
    resp.raise_for_status()

    # The admin owner.
    booking = _Booking(admin_client, admin_client)
    try:
        await booking.start(dut_a["id"], dut_b["id"])
        answer = await _ask_runs(base_url, admin_token, booking.reservation_id)
        _assert_wiring_runs_named(answer, switch, driver)
        answer = await _ask(base_url, admin_token, booking.reservation_id, "seed topology_name", [])
        assert answer == f"the seed gives topology_name as {booking.topology_name}"
    finally:
        await booking.stop()

    # The regular owner, granted the switch, then not.
    booking = _Booking(user_client, admin_client)
    try:
        await booking.start(dut_a["id"], dut_b["id"])
        answer = await _ask_runs(base_url, user_token, booking.reservation_id)
        _assert_wiring_runs_named(answer, switch, driver)
        answer = await _ask(base_url, user_token, booking.reservation_id, "seed topology_name", [])
        assert answer == f"the seed gives topology_name as {booking.topology_name}"

        resp = await admin_client.post(
            f"/inventory/device-groups/{user_device_group}/devices/bulk-remove",
            json={"device_ids": [switch["id"]]},
        )
        assert resp.status_code == 200, resp.text
        resp = await user_client.get(f"/inventory/devices/{switch['id']}")
        assert resp.status_code == 404, resp.text
        answer = await _ask_runs(base_url, user_token, booking.reservation_id)
        assert answer == "the reservation has 0 runs"
    finally:
        await booking.stop()
