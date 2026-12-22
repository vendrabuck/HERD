"""What the assistant hands the model for a path across a transit switch (issue #2149).

Against a running stack on the scripted AI mock: two DUTs are cabled to each other
through two switches, so cabling answers two shortest paths between them. The session's
regular user is granted the two DUTs and ONE of the switches through a device group, and
books the two DUTs; an admin books them too, on another day. Each asks the assistant,
with the mock's `path` directive, how the two DUTs connect. The mock calls find_path,
the product dispatches it to the real cabling and inventory with the asker's own token,
and the mock answers with every hop written exactly as the tool result gave it: the
device's name, else the words the result gives for a nameless hop, else `id <uuid>`.
So the answer is what the service sent to the model (AI-TOOL-16):

- the admin's paths name both switches;
- the user's paths name the switch they are granted, and the other is "a device you
  cannot see", with neither that switch's name nor its id anywhere in the answer;
- neither answer holds an id.

A real model's own wording is not judged here (`make test-integration-ai` is the
opt-in for that). Self-seeding: a mock L1 driver and template, the two switches, the two
DUTs (through `fresh_devices`), the cables, then the grant (cabling refuses a cable
between devices of different device groups, so the grant comes after the cables).
Teardown follows the contract: each reservation is cancelled first, a cancel that does
not answer 204 failing the test (`_cancel_checked`), and every device goes through
`delete_device_checked`, which removes its cables first.
"""

import io
import re
import tarfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from _ai_helpers import ai_mock_module, ai_mock_settings, require_ai_mock

from ._device_teardown import delete_device_checked

pytestmark = pytest.mark.asyncio

_MOCK_L1_DIR = Path(__file__).resolve().parents[2] / "drivers" / "mock_l1"
_UUID = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")


def _mock_l1_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            tf.add(_MOCK_L1_DIR / name, arcname=name)
    return buf.getvalue()


@pytest.fixture
async def two_switches(admin_client):
    """Two mock L1 switches with their own driver and template, deleted afterwards."""
    suffix = uuid.uuid4().hex[:8]
    driver = template = None
    switches: list[dict] = []
    try:
        files = {"file": ("mock_l1.tar.gz", _mock_l1_tarball(), "application/gzip")}
        data = {
            "name": f"int-2149-l1-{suffix}",
            "connection_type": "Layer 1 Switch",
            "description": "assistant path names integration mock L1 driver",
        }
        resp = await admin_client.post("/inventory/drivers", files=files, data=data)
        resp.raise_for_status()
        driver = resp.json()
        resp = await admin_client.post(
            "/inventory/templates",
            json={
                "name": f"int-2149-l1-tmpl-{suffix}",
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
        for role in ("granted", "hidden"):
            resp = await admin_client.post(
                "/inventory/devices",
                json={
                    "name": f"int-2149-{role}-sw-{suffix}",
                    "template_id": template["id"],
                    "topology_type": "PHYSICAL",
                    "status": "AVAILABLE",
                    "field_data": {"model": "test"},
                },
            )
            resp.raise_for_status()
            switches.append(resp.json())
        yield switches[0], switches[1]
    finally:
        for switch in switches:
            await delete_device_checked(admin_client, switch["id"])
        if template:
            await admin_client.delete(f"/inventory/templates/{template['id']}")
        if driver:
            await admin_client.delete(f"/inventory/drivers/{driver['id']}")


@pytest.fixture
async def grant_to_user(admin_client, user_client):
    """A call that shows the given devices to the session's regular user through a
    device group; the groups are deleted afterwards."""
    suffix = uuid.uuid4().hex[:8]
    me = await user_client.get("/auth/me")
    me.raise_for_status()
    assert me.json()["role"] == "user"
    made: dict[str, str] = {}

    async def grant(device_ids: list[str]) -> None:
        resp = await admin_client.post(
            "/auth/groups", json={"name": f"int-2149-ug-{suffix}", "description": "paths"}
        )
        resp.raise_for_status()
        made["user_group"] = resp.json()["id"]
        resp = await admin_client.post(
            f"/auth/groups/{made['user_group']}/members/bulk",
            json={"user_ids": [me.json()["id"]]},
        )
        resp.raise_for_status()
        resp = await admin_client.post(
            "/inventory/device-groups",
            json={"name": f"int-2149-dg-{suffix}", "description": "paths"},
        )
        resp.raise_for_status()
        made["device_group"] = resp.json()["id"]
        resp = await admin_client.post(
            f"/inventory/device-groups/{made['device_group']}/devices/bulk",
            json={"device_ids": device_ids},
        )
        resp.raise_for_status()
        resp = await admin_client.post(
            f"/inventory/device-groups/{made['device_group']}/permissions/bulk",
            json={"user_group_ids": [made["user_group"]]},
        )
        resp.raise_for_status()

    try:
        yield grant
    finally:
        if "device_group" in made:
            await admin_client.delete(f"/inventory/device-groups/{made['device_group']}")
        if "user_group" in made:
            await admin_client.delete(f"/auth/groups/{made['user_group']}")


async def _cable(admin_client, a_id: str, a_port: str, b_id: str, b_port: str) -> None:
    resp = await admin_client.post(
        "/cabling/connections",
        json={
            "device_a_id": a_id,
            "port_a": a_port,
            "device_b_id": b_id,
            "port_b": b_port,
            "connection_type": "L1",
        },
    )
    assert resp.status_code in (200, 201), resp.text


async def _book(client, device_ids: list[str], days_ahead: int) -> str:
    """A booking days ahead: PENDING, so nothing is provisioned; the assistant answers
    in every status (AI-CONV-5)."""
    start = datetime.now(timezone.utc) + timedelta(days=days_ahead)
    resp = await client.post(
        "/reservations/",
        json={
            "device_ids": device_ids,
            "purpose": "assistant path names integration",
            "start_time": start.isoformat(),
            "end_time": (start + timedelta(hours=1)).isoformat(),
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _ask_path(base_url, token, reservation_id, source_id, target_id) -> dict:
    async with httpx.AsyncClient(verify=False, timeout=60.0) as client:
        resp = await client.post(
            f"{base_url}/ai/reservations/{reservation_id}/assistant",
            json={"question": f"herd-ai-mock:path {source_id} {target_id}"},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200, f"expected 200, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert body["model"] == ai_mock_settings()["AI_MODEL"]
    assert [(c["name"], c["error"]) for c in body["tool_calls"]] == [("find_path", None)]
    return body


def _paths_in(answer: str) -> set[str]:
    """The `path <n>: ...` parts of the mock's answer, without their numbers (cabling
    does not promise an order of equal-length paths)."""
    prefix = "herd-ai-mock answer: the devices are connected; "
    assert answer.startswith(prefix), answer
    parts = answer[len(prefix) :].split("; ")
    assert all(re.match(r"path \d+: ", part) for part in parts), answer
    return {part.split(": ", 1)[1] for part in parts}


def _line(*names: str) -> str:
    return " to ".join(names)


@pytest.mark.timeout(120)
async def test_the_assistant_names_each_hop_the_asker_may_read_and_no_other(
    base_url,
    admin_client,
    admin_token,
    user_client,
    user_token,
    fresh_devices,
    two_switches,
    grant_to_user,
):
    require_ai_mock()
    hidden_words = ai_mock_module().hop_words(
        {"device_name": None, "device_description": "a device you cannot see"}
    )
    dut_a, dut_b = await fresh_devices(2)
    granted, hidden = two_switches
    await _cable(admin_client, dut_a["id"], "eth0", granted["id"], "p1")
    await _cable(admin_client, granted["id"], "p2", dut_b["id"], "eth0")
    await _cable(admin_client, dut_a["id"], "eth1", hidden["id"], "p1")
    await _cable(admin_client, hidden["id"], "p2", dut_b["id"], "eth1")
    await grant_to_user([dut_a["id"], dut_b["id"], granted["id"]])

    user_booking = admin_booking = None
    try:
        user_booking = await _book(user_client, [dut_a["id"], dut_b["id"]], days_ahead=2)
        admin_booking = await _book(admin_client, [dut_a["id"], dut_b["id"]], days_ahead=3)

        # The admin: both switches named.
        body = await _ask_path(base_url, admin_token, admin_booking, dut_a["id"], dut_b["id"])
        assert _paths_in(body["answer"]) == {
            _line(dut_a["name"], granted["name"], dut_b["name"]),
            _line(dut_a["name"], hidden["name"], dut_b["name"]),
        }
        assert _UUID.search(body["answer"]) is None

        # The regular user: the granted switch named, the other described in words.
        body = await _ask_path(base_url, user_token, user_booking, dut_a["id"], dut_b["id"])
        assert _paths_in(body["answer"]) == {
            _line(dut_a["name"], granted["name"], dut_b["name"]),
            _line(dut_a["name"], hidden_words, dut_b["name"]),
        }
        assert hidden["name"] not in body["answer"]
        assert _UUID.search(body["answer"]) is None

        # Nothing widened: the hidden switch is still out of the user's own reads.
        resp = await user_client.get(f"/inventory/devices/{hidden['id']}")
        assert resp.status_code == 404, resp.text
        resp = await user_client.post(
            "/inventory/devices/batch", json={"device_ids": [hidden["id"]]}
        )
        assert resp.status_code == 200 and resp.json()["items"] == []
    finally:
        await _cancel_checked(
            (user_client, user_booking),
            (admin_client, admin_booking),
        )


async def _cancel_checked(*bookings) -> None:
    """Cancel each booking (the reservation DELETE), every one attempted before any
    refusal fails the test: a cancel answers 204, also on a booking already terminal
    (RES-CANCEL-3), so anything else would leave a live reservation holding the
    devices, whose checked deletes in the fixtures' teardown would then fail."""
    refused = []
    for client, reservation_id in bookings:
        if reservation_id:
            resp = await client.delete(f"/reservations/{reservation_id}")
            if resp.status_code != 204:
                refused.append((reservation_id, resp.status_code, resp.text))
    assert not refused, f"a reservation could not be cancelled during teardown: {refused}"
